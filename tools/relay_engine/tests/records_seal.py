"""Give test ledgers file identity and a case-owned real seal service."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import sqlite3
import tempfile
from uuid import uuid4

from relay_engine import approval_seal, approvals


@dataclass
class _Binding:
    directory: Path
    install: object = None
    ledgers: dict = field(default_factory=dict)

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
        binding.stop()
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
    binding = getattr(case, "_records_seal_binding", None)
    if binding is None:
        folder = tempfile.TemporaryDirectory()
        try:
            binding = _Binding(Path(folder.name))
            binding.start()
        except BaseException:
            folder.cleanup()
            raise
        case.addCleanup(folder.cleanup)
        case.addCleanup(binding.stop)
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
    with closing(copy.execute("SELECT id FROM projects ORDER BY id")) as cursor:
        projects = cursor.fetchall()
    fd = os.open(path, os.O_RDONLY)
    try:
        for project, in projects:
            copy.execute("BEGIN IMMEDIATE").close()
            chain = approvals.mint_chain(copy, project, predecessor=None, job_id=None)
            copy.commit()
            approval_seal.set_current(project, chain, ledger_fd=fd, expected=None, bind="first")
    finally:
        os.close(fd)
    binding.ledgers[copy] = (path, isolation)
    return copy


def restart(case, conn):
    binding = getattr(case, "_records_seal_binding", None)
    if binding is None or binding.install is None or conn not in binding.ledgers:
        raise RuntimeError("seal_not_installed_for_ledger")
    path, isolation = binding.ledgers.pop(conn)
    conn.close()
    binding.stop()
    reopened = _open(case, path, isolation)
    binding.start()
    binding.ledgers[reopened] = (path, isolation)
    return reopened
