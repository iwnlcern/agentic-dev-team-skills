"""Bind a Store job's ledger write to its recorded file identity."""
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import sqlite3

from relay_engine import seal_slots, store_layout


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


def _identity(fd: int) -> Witness:
    info = os.fstat(fd)
    ledger = seal_slots.file_identity(fd)
    return Witness(info.st_dev, ledger.inode, ledger.uuid)


def _open(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)


def witness(guard: StoreGuard, path) -> Witness:
    target = Path(path)
    root = store_layout.resolve_root(target.parent.parent.parent)
    ledger = store_layout.ledger_path(root, target.parent.name)
    if target.parent.parent.name != 'projects' or target.name != ledger.name:
        raise ValueError('witness requires a Store ledger path')
    guard.check(root)
    fd = _open(ledger)
    try:
        return _identity(fd)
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
            guard.check(root)
            yield BoundLedger(conn, fd, guard, root, path, identity)
    finally:
        os.close(fd)
