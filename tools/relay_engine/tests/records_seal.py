"""Give test ledgers file identity on one real seal per fixture scope."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import sqlite3
import tempfile
from uuid import uuid4

from relay_engine import approval_seal, approvals


_owner = None


@dataclass
class _Binding:
    directory: Path
    install: object = None
    ledgers: dict = field(default_factory=dict)
    parent: object = None
    returns: dict = field(default_factory=dict)

    def point(self, project, chain, fd):
        previous = (None if approval_seal.folder_state(project) == "absent"
                    else approval_seal.current_chain(project))
        approval_seal.set_current(project, chain, ledger_fd=fd, expected=previous, bind="first")
        if self.parent is not None:
            original = self.returns.get(project, (previous, None))[0]
            self.returns[project] = (original, chain)

    def close(self):
        global _owner
        if self.parent is not None:
            for project, (original, current) in reversed(tuple(self.returns.items())):
                if approval_seal.current_chain(project) == current:
                    approval_seal.return_current(project, original, expected=current)
            self.returns.clear()
        elif _owner is self:
            self.stop()
            _owner = None

    def start(self):
        scope = approval_seal.install(approval_seal.SealService(
            self.directory / "seal", runtime_instance_id=str(uuid4()),
            clock_ms=approvals._at_ms, report=lambda _report: None,
        ))
        scope.__enter__()
        self.install = scope

    def stop(self):
        if self.install is not None:
            scope, self.install = self.install, None
            scope.__exit__(None, None, None)


def retire(case):
    binding = getattr(case, "_records_seal_binding", None)
    if binding is not None:
        binding.close()
        del case._records_seal_binding


@contextmanager
def using_seal(case, service):
    binding = case._records_seal_binding
    original = approval_seal._installed()
    binding.stop()
    try:
        with approval_seal.install(service):
            yield
    finally:
        scope = approval_seal.install(original)
        scope.__enter__()
        binding.install = scope


def _binding(case):
    global _owner
    binding = getattr(case, "_records_seal_binding", None)
    if binding is None:
        folder = tempfile.TemporaryDirectory()
        try:
            binding = _Binding(Path(folder.name), parent=_owner)
            if _owner is None:
                binding.start()
                _owner = binding
        except BaseException:
            folder.cleanup()
            raise
        def release():
            binding.close()
            if getattr(case, "_records_seal_binding", None) is binding:
                del case._records_seal_binding

        case.addCleanup(folder.cleanup)
        case.addCleanup(release)
        case._records_seal_binding = binding
    return binding


def _open(case, path, isolation):
    conn = sqlite3.connect(path, isolation_level=isolation)
    case.addCleanup(conn.close)
    conn.execute("PRAGMA foreign_keys = ON").close()
    return conn


def bind_real_seal(case, conn):
    binding = _binding(case)
    if conn in binding.ledgers:
        return conn
    path = binding.directory / (str(uuid4()) + ".db")
    isolation = conn.isolation_level
    copy = _open(case, path, isolation)
    conn.backup(copy)
    conn.close()
    return _bind_file(binding, copy, path)


def bind_existing_ledger(case, conn):
    """Mint and bind the original fixture on-disk ledger, without copying it."""
    binding = _binding(case)
    if conn in binding.ledgers:
        return conn
    with closing(conn.execute("PRAGMA database_list")) as files:
        path = next(row[2] for row in files if row[1] == "main")
    if not path:
        raise ValueError("bound fixture needs a named ledger file")
    return _bind_file(binding, conn, path, reuse_existing=True)


def _bind_file(binding, conn, path, *, reuse_existing=False):
    with closing(conn.execute("SELECT id FROM projects ORDER BY id")) as cursor:
        projects = cursor.fetchall()
    fd = os.open(path, os.O_RDONLY)
    try:
        for project, in projects:
            conn.execute("BEGIN IMMEDIATE").close()
            try:
                chain = None
                if reuse_existing and (approval_seal.folder_state(project) == 'absent'
                                       or approval_seal.current_chain(project) is None):
                    try:
                        chain = approvals._current_chain(conn, project)
                    except approvals.RecordsFault as error:
                        if error.cause != 'authority.chain-missing':
                            raise
                if chain is None:
                    chain = approvals.mint_chain(conn, project, predecessor=None, job_id=None)
                conn.commit()
            finally:
                if conn.in_transaction:
                    conn.rollback()
            binding.point(project, chain, fd)
    finally:
        os.close(fd)
    binding.ledgers[conn] = (path, conn.isolation_level)
    return conn


def adopt_copy(case, source, project_id, job_id, now_ms):
    from relay_engine import restore_cancel

    binding = _binding(case)
    path = binding.directory / (str(uuid4()) + ".db")
    isolation = source.isolation_level
    copy = _open(case, path, isolation)
    source.backup(copy)
    restore_cancel.cancel_all(copy, project_id, job_id, now_ms)
    copy.execute("BEGIN IMMEDIATE").close()
    try:
        chain = approvals._current_chain(copy, project_id)
        number = approvals._highest(copy, project_id, chain)
        successor = approvals.mint_chain(
            copy, project_id, predecessor=(chain, number), job_id=job_id,
        )
        copy.commit()
    finally:
        if copy.in_transaction:
            copy.rollback()
    fd = os.open(path, os.O_RDONLY)
    try:
        binding.point(project_id, successor, fd)
    finally:
        os.close(fd)
    binding.ledgers[copy] = (path, isolation)
    return copy


def restart(case, conn):
    binding = getattr(case, "_records_seal_binding", None)
    owner = (binding.parent or binding) if binding is not None else None
    if owner is None or owner.install is None or conn not in binding.ledgers:
        raise RuntimeError("seal_not_installed_for_ledger")
    path, isolation = binding.ledgers.pop(conn)
    conn.close()
    owner.stop()
    reopened = _open(case, path, isolation)
    owner.start()
    binding.ledgers[reopened] = (path, isolation)
    return reopened
