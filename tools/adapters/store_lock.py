"""Bounded, descriptor-owned locks for private adapter stores."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import time
from typing import Iterator

WINDOWS: str = "windows"
PENDING_ENDS: str = "pending-ends"
STORE_LOCK_WAIT_S: float = 0.5


class StoreLockBusy(Exception):
    """The caller did not acquire the store before its wait expired."""


@contextmanager
def held(store: str, *, home: Path, deadline: float | None) -> Iterator[None]:
    if store not in (WINDOWS, PENDING_ENDS):
        raise ValueError("unknown adapter store")
    now = time.monotonic()
    until = now + STORE_LOCK_WAIT_S
    if deadline is not None:
        until = min(until, deadline)
    if now >= until:
        raise StoreLockBusy(store)
    directory = Path(home) / ".adt" / store
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise PermissionError("adapter store directory owner")
        os.fchmod(fd, 0o700)
        while True:
            if time.monotonic() >= until:
                raise StoreLockBusy(store)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise StoreLockBusy(store) from None
                time.sleep(min(0.01, remaining))
        yield
    finally:
        os.close(fd)
