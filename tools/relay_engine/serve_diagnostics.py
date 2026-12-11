"""The serve's diagnostic sink: one bounded record per reported exception, kept in the store root."""

from collections import deque
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import stat
import threading
import traceback

NAME = 'serve-diagnostics.log'
ROTATED = NAME + '.1'
RECORD_CAP = 2048
LOG_CAP = 65536
FRAME_LIMIT = 20
_SOURCE = Path(__file__).resolve().parents[2]
# Members a birth creates only after its exact-member checks have passed
# (store_layout.IncumbentGuard._materialize_birth); a root without both gets no file.
_BORN_MEMBERS = ('machine.sqlite3', 'projects')
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _qualified(kind):
    return f'{kind.__module__}.{kind.__qualname__}'[:128]


def record_line(exc):
    """One JSON line: time, type names and source-tree frames; no exception text."""
    frames = deque(maxlen=FRAME_LIMIT)
    for frame, line in traceback.walk_tb(exc.__traceback__):
        code = frame.f_code
        path = Path(code.co_filename)
        if not path.is_relative_to(_SOURCE):
            continue
        relative = path.relative_to(_SOURCE)
        if '..' not in relative.parts:
            frames.append({'file': relative.as_posix(), 'line': line, 'function': code.co_name})
    linked = exc.__cause__ if exc.__cause__ is not None else exc.__context__
    record = {
        'timestamp': datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z'),
        'exception': _qualified(type(exc)),
        'cause': None if linked is None else _qualified(type(linked)),
        'frames': [],
    }
    while True:
        record['frames'] = list(frames)
        line = (json.dumps(record, ensure_ascii=True, separators=(',', ':')) + '\n').encode('ascii')
        if len(line) <= RECORD_CAP or not frames:
            return line
        frames.popleft()


def _safe(info):
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)


def _open_log(root_fd):
    fd = os.open(NAME, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                 0o600, dir_fd=root_fd)
    if not _safe(os.fstat(fd)):
        os.close(fd)
        return None
    return fd


def _append(root_name, line):
    root_fd = os.open(root_name, _DIRECTORY)
    try:
        try:
            for member in _BORN_MEMBERS:
                os.stat(member, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        fd = _open_log(root_fd)
        if fd is None:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            if os.fstat(fd).st_size + len(line) > LOG_CAP:
                # Rotate under the lock: the newest records always stay in the current file.
                os.rename(NAME, ROTATED, src_dir_fd=root_fd, dst_dir_fd=root_fd)
                # Once closed, the number is no longer this function's: another thread may
                # reuse it, so a failed or refused reopen leaves nothing here to close.
                held, fd = fd, None
                os.close(held)
                fd = _open_log(root_fd)
                if fd is None:
                    return False
                fcntl.flock(fd, fcntl.LOCK_EX)
            return os.write(fd, line) == len(line)
        finally:
            if fd is not None:
                os.close(fd)
    finally:
        os.close(root_fd)


class ServeSink:
    """A diagnostic sink for adt engine serve. It never raises."""

    def __init__(self, store_root):
        self._root = os.fspath(store_root)
        self._lock = threading.Lock()

    def __call__(self, exc):
        try:
            line = record_line(exc)
            with self._lock:
                _append(self._root, line)
        except Exception:
            # A lost diagnostic never changes the caller's answer or exit status.
            pass
