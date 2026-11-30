"""Bind a Store job's ledger write to its recorded file identity."""
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
import json
import os
from pathlib import Path
import sqlite3
from types import MappingProxyType

from relay_engine import approvals, restore_cancel, seal_slots, store_layout, store_steps, submit


class GuardLost(Exception):
    """The incumbent lock is no longer held as required."""


class GuardMismatch(Exception):
    """The held incumbent lock belongs to a different root."""


class BindRefused(Exception):
    def __init__(self, step: int, path: Path):
        self.step, self.path = step, path
        super().__init__(f'ledger identity refused at step {step}: {path}')


class BindStopped(Exception):
    def __init__(self, step: int, path: Path):
        self.step, self.path = step, path
        super().__init__(f'ledger identity changed at step {step}: {path}')


@dataclass(frozen=True)
class StoreGuard:
    _incumbent: store_layout.IncumbentGuard

    @classmethod
    def of(cls, incumbent: store_layout.IncumbentGuard) -> 'StoreGuard':
        return cls(incumbent)

    def check(self, root) -> None:
        try:
            self._incumbent.check(root)
        except store_layout.LayoutFault as error:
            if error.cause == 'incumbent-invalid':
                raise GuardLost(root) from error
            if error.cause == 'incumbent-other-root':
                raise GuardMismatch(root) from error
            raise


@dataclass(frozen=True)
class Witness:
    dev: int
    ino: int
    uuid: bytes | None
    chains: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))


def _identity(fd: int) -> Witness:
    info = os.fstat(fd)
    ledger = seal_slots.file_identity(fd)
    return Witness(info.st_dev, ledger.inode, ledger.uuid)


def _open(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)


def _chain_numbers(conn, project_id):
    with submit.read_guard(conn), closing(conn.execute(
            'SELECT c.chain_id, max(e.number) FROM approval_chains AS c'
            ' LEFT JOIN authority_events AS e'
            ' ON e.project_id=c.project_id AND e.chain_id=c.chain_id'
            ' WHERE c.project_id=? GROUP BY c.chain_id', (project_id,))) as rows:
        return {chain: number for chain, number in rows}


def witness(guard: StoreGuard, path) -> Witness:
    target = Path(path)
    root = store_layout.resolve_root(target.parent.parent.parent)
    ledger = store_layout.ledger_path(root, target.parent.name)
    if target.parent.parent.name != 'projects' or target.name != ledger.name:
        raise ValueError('witness requires a Store ledger path')
    guard.check(root)
    fd = _open(ledger)
    try:
        identity = _identity(fd)
        _check_path(ledger, identity, 2)
        # The incumbent guard excludes engine writers. A surviving WAL must be
        # read, but without one an immutable read avoids creating sidecars.
        wal = ledger.with_name(ledger.name + '-wal')
        if wal.exists():
            if not ledger.with_name(ledger.name + '-shm').exists():
                raise BindRefused(2, ledger)
            mode = '?mode=ro'
        else:
            mode = '?mode=ro&immutable=1'
        with closing(sqlite3.connect(ledger.as_uri() + mode, uri=True)) as conn:
            chains = _chain_numbers(conn, target.parent.name)
        _check_path(ledger, identity, 2)
        guard.check(root)
        return replace(identity, chains=MappingProxyType(chains))
    finally:
        os.close(fd)


def _check_path(path: Path, identity: Witness, step: int) -> None:
    fault = BindRefused if step == 2 else BindStopped
    try:
        info = os.lstat(path)
    except OSError as error:
        raise fault(step, path) from error
    if (info.st_dev, info.st_ino) != (identity.dev, identity.ino):
        raise fault(step, path)


@dataclass(frozen=True)
class BoundLedger:
    conn: sqlite3.Connection
    fd: int
    _guard: StoreGuard
    _root: Path
    _path: Path
    _identity: Witness

    def after_write(self) -> None:
        """Recheck the named file after the caller commits its transaction."""
        self._guard.check(self._root)
        _check_path(self._path, self._identity, 6)


@contextmanager
def bound_ledger(guard: StoreGuard, root, project_id: str, witness: Witness) -> Iterator[BoundLedger]:
    root = store_layout.resolve_root(root)
    guard.check(root)
    path = store_layout.ledger_path(root, project_id)
    try:
        fd = _open(path)
    except OSError as error:
        raise BindRefused(1, path) from error
    try:
        try:
            identity = _identity(fd)
        except OSError as error:
            raise BindRefused(1, path) from error
        if identity.dev != witness.dev or not seal_slots.identities_match(
                seal_slots.LedgerIdentity(witness.ino, witness.uuid),
                seal_slots.LedgerIdentity(identity.ino, identity.uuid)):
            raise BindRefused(1, path)
        _check_path(path, identity, 2)
        with closing(store_layout.open_ledger(root, project_id)) as conn:
            _check_path(path, identity, 4)
            if _chain_numbers(conn, project_id) != witness.chains:
                raise BindRefused(4, path)
            guard.check(root)
            yield BoundLedger(conn, fd, guard, root, path, identity)
    finally:
        os.close(fd)


def _journal_step(journal, step, project_id):
    with closing(journal._conn.execute(
            'SELECT id, before_state, after_state, observed FROM intents'
            ' LEFT JOIN receipts ON intent_id=id WHERE step=? AND target=?',
            (step, store_steps._json(project_id)))) as rows:
        row = rows.fetchone()
        if row is None:
            return None
        if rows.fetchone() is not None:
            raise store_steps.StepStateUnknown('one intent', step, 'multiple intents')
    return (row[0], json.loads(row[1]), json.loads(row[2]),
            None if row[3] is None else json.loads(row[3]))


def _check_bound(bound, project_id, *, clean=True):
    bound._guard.check(bound._root)
    if bound._path != store_layout.ledger_path(bound._root, project_id):
        raise GuardMismatch(bound._path)
    _check_path(bound._path, bound._identity, 4)
    if clean and bound.conn.in_transaction:
        raise ValueError('journal step needs a clean ledger connection')


def _job_step(state, job_id):
    if state['job_id'] != job_id:
        raise store_steps.StepStateUnknown(state['job_id'], job_id, 'different restore job')


def cut(journal, bound, project_id, job_id, now_ms) -> int:
    _check_bound(bound, project_id)
    old = _journal_step(journal, 'live-cut', project_id)
    if old is not None:
        ident, preimage, wanted, receipt = old
        _job_step(wanted, job_id)
        if receipt is not None:
            return receipt['cut_handle']

    row = restore_cancel.row_of(bound.conn, project_id)
    observed = None if row is None else asdict(row)
    if old is None:
        ident = journal.intent('live-cut', project_id, observed, {'job_id': job_id})
    elif row is not None and row.job_id == job_id:
        if row.released_at is not None:
            raise store_steps.StepStateUnknown(preimage, wanted, observed)
    elif observed != preimage:
        raise store_steps.StepStateUnknown(preimage, wanted, observed)

    result = restore_cancel.cancel_all(bound.conn, project_id, job_id, now_ms)
    bound.after_write()
    journal.receipt(ident, {'cut_handle': result.cut_handle})
    return result.cut_handle


@dataclass(frozen=True)
class MintIntent:
    id: int
    project_id: str
    job_id: str
    predecessor: tuple[str, int] | None
    _bound: BoundLedger = field(repr=False, compare=False)


def _mint_state(job_id, predecessor):
    return {'job_id': job_id, 'predecessor': None if predecessor is None else list(predecessor)}


def mint_intent(journal, project_id, job_id, *, predecessor, bound) -> MintIntent:
    _check_bound(bound, project_id)
    done = _journal_step(journal, 'live-cut', project_id)
    if done is None or done[3] is None:
        raise store_steps.StepStateUnknown('committed cut', job_id, 'no cut receipt')
    _job_step(done[2], job_id)
    wanted = _mint_state(job_id, predecessor)
    old = _journal_step(journal, 'live-mint', project_id)
    if old is None:
        ident = journal.intent('live-mint', project_id, None, wanted)
    else:
        ident, _, recorded, _ = old
        if wanted != recorded:
            raise store_steps.StepStateUnknown(recorded, wanted, 'different mint intent')
    return MintIntent(ident, project_id, job_id, predecessor, bound)


def committed_mint(conn, intent: MintIntent) -> str | None:
    if conn.in_transaction:
        raise ValueError('committed mint lookup needs a clean ledger connection')
    return _mint_for_job(conn, intent)


def _mint_for_job(conn, intent):
    with submit.read_guard(conn), closing(conn.execute(
            'SELECT chain_id FROM approval_chains WHERE project_id=? AND settle_job_id=?',
            (intent.project_id, intent.job_id))) as rows:
        row = rows.fetchone()
        if row is None:
            return None
        if rows.fetchone() is not None:
            raise store_steps.StepStateUnknown('one mint', intent.job_id, 'multiple chains')
    return row[0]


def stage_mint(conn, intent: MintIntent) -> str:
    if conn is not intent._bound.conn:
        raise GuardMismatch(intent._bound._path)
    _check_bound(intent._bound, intent.project_id, clean=False)
    if not conn.in_transaction:
        raise ValueError('staging a mint needs a caller transaction')
    row = restore_cancel.row_of(conn, intent.project_id)
    if row is None or row.job_id != intent.job_id or row.released_at is not None:
        raise store_steps.StepStateUnknown('unreleased cut', intent.job_id, row)
    existing = _mint_for_job(conn, intent)
    if existing is not None:
        return existing
    return approvals.mint_chain(conn, intent.project_id, predecessor=intent.predecessor,
                                job_id=intent.job_id)


def publish_mint(journal, bound, intent: MintIntent, chain_id: str) -> None:
    bound.after_write()
    _check_bound(bound, intent.project_id)
    recorded = _journal_step(journal, 'live-mint', intent.project_id)
    wanted = _mint_state(intent.job_id, intent.predecessor)
    if recorded is None or (recorded[0], recorded[2]) != (intent.id, wanted):
        raise store_steps.StepStateUnknown(intent, 'recorded mint intent', recorded)
    committed = committed_mint(bound.conn, intent)
    if committed is None:
        return
    if committed != chain_id:
        raise store_steps.StepStateUnknown(committed, chain_id, 'different minted chain')
    journal.receipt(intent.id, {'chain': chain_id})
