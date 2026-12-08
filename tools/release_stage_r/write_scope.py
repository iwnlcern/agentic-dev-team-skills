"""Check R10 harness writes without inspecting terminal input or other processes."""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import fcntl
import os
from pathlib import Path
import sqlite3
import stat
import sys
from urllib.parse import unquote, urlsplit

_ACTIVE = ContextVar('r10_write_scope', default=None)
_READ_ONLY_URI = ContextVar('r10_read_only_uri', default=None)
_INSTALLED = False
_WRITE_OPEN = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_PATH_EVENTS = {'os.mkdir': 2, 'os.remove': 1, 'os.rmdir': 1, 'os.chmod': 2, 'os.chown': 3,
                'os.utime': 3, 'os.truncate': None, 'shutil.rmtree': 1}
_PROTECTED = {'seats', 'keys', 'slips', 'approvals', 'relays', '.engine', 'ledger.db'}


class ScopeViolation(ValueError):
    pass


def step_scratch(fallback):
    scope = _ACTIVE.get()
    return scope.root if scope is not None else fallback


def permit_r10_child(kind, argv, cwd):
    scope = _ACTIVE.get()
    return nullcontext() if scope is None else scope.child(kind, tuple(argv), cwd)


def connect_read_only(path, *, immutable):
    # The audit arguments omit uri=. Authorize only this exact explicit URI call.
    uri = path.as_uri() + ('?mode=ro&immutable=1' if immutable else '?mode=ro')
    token = _READ_ONLY_URI.set(uri)
    try:
        return sqlite3.connect(uri, uri=True)
    finally:
        _READ_ONLY_URI.reset(token)


def _fd_path(fd):
    if sys.platform == 'darwin':
        return Path(os.fsdecode(fcntl.fcntl(fd, getattr(fcntl, 'F_GETPATH', 50), bytes(1024)).split(b'\0', 1)[0]))  # F_GETPATH
    return Path(os.readlink(f'/proc/self/fd/{fd}'))


def _path(value, dir_fd=None):
    if isinstance(value, int):
        return _fd_path(value).resolve()
    path = Path(os.fsdecode(value))
    if not path.is_absolute() and dir_fd is not None and dir_fd >= 0:
        path = _fd_path(dir_fd) / path
    return path.resolve()


def _hook(event, args):
    scope = _ACTIVE.get()
    if scope is None:
        return
    if event == 'subprocess.Popen':
        executable, argv, cwd, _ = args
        request = (os.fsdecode(executable), tuple(argv) if isinstance(argv, (list, tuple)) else None,
                   Path(cwd).resolve() if cwd is not None else None)
        if request != scope.allowed_child:
            scope.reject(event, _path(executable), 'unlisted harness child process')
    elif event in ('os.system', 'os.exec', 'os.posix_spawn', 'os.fork', 'os.forkpty'):
        scope.reject(event, scope.root, 'unlisted harness child process')
    elif event == 'open' and args[2] & _WRITE_OPEN:
        path = _path(args[0])
        # These character devices support the existing terminal and child I/O.
        if (path in (Path('/dev/tty'), Path(os.devnull))
                and not args[2] & (os.O_CREAT | os.O_TRUNC | os.O_APPEND)
                and stat.S_ISCHR(path.stat().st_mode)):
            return
        scope.check(event, path)
    elif event in _PATH_EVENTS:
        index = _PATH_EVENTS[event]
        scope.check(event, _path(args[0], args[index] if index is not None else None))
    elif event in ('os.rename', 'os.link'):
        for offset in (0, 1):
            scope.check(event, _path(args[offset], args[offset + 2]))
    elif event == 'os.symlink':
        scope.reject(event, _path(args[1], args[2]), 'symbolic link write')
    elif event == 'sqlite3.connect':
        value = os.fsdecode(args[0])
        uri = urlsplit(value)
        if value == _READ_ONLY_URI.get():
            return
        scope.check(event, _path(unquote(uri.path) if uri.scheme == 'file' else value))


class WriteScope:
    """Audit Python file writes by this harness, not kernel writes by child processes."""

    def __init__(self, root, repo):
        self.root = root.resolve()
        self.repo = repo
        self.store = self.root / 'store'
        self.allowed_child = None
        self.checked = 0
        self.denied = []
        self.allowed = ()
        self.relocation = None

    @contextmanager
    def observe(self):
        global _INSTALLED

        if not _INSTALLED:
            sys.addaudithook(_hook)
            _INSTALLED = True
        token = _ACTIVE.set(self)
        previous_bytecode = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            yield
        finally:
            sys.dont_write_bytecode = previous_bytecode
            _ACTIVE.reset(token)

    @contextmanager
    def child(self, kind, argv, cwd):
        repo = self.repo / 'tools'
        cwd = Path(cwd).resolve()
        if kind == 'fixture':
            allowed = (self.root.name == 'fixture'
                       and argv[:5] == (sys.executable, '-s', '-E', '-B', str(repo / 'relay'))
                       and (argv[5:7] in (('daemon', 'start'), ('daemon', 'stop')) or argv[5:6] == ('submit',)))
        elif kind == 'service':
            allowed = argv[:5] == (sys.executable, '-s', '-E', '-B', str(repo / 'isolated-start.py'))
        elif kind == 'operator':
            from .operator_acts import _FOREGROUND_EXEC

            allowed = (argv[:3] == (sys.executable, '-c', _FOREGROUND_EXEC)
                       and argv[4:6] == (sys.executable, str(repo / 'adt'))
                       and (argv[6:9] in (('store', 'migrate', 'start'), ('store', 'migrate', 'continue'),
                                          ('store', 'migrate', 'undo')) or argv[6:8] == ('store', 'unmark')))
        else:
            allowed = False
        if not allowed or cwd != self.root:
            self.reject('subprocess.Popen', _path(argv[0]), 'unlisted harness child process')
        previous = self.allowed_child
        self.allowed_child = (argv[0], argv, cwd)
        try:
            yield
        finally:
            self.allowed_child = previous

    @contextmanager
    def preserve(self, *paths, subtree=False):
        previous = self.allowed
        self.allowed += tuple((path.resolve(), subtree) for path in paths)
        try:
            yield
        finally:
            self.allowed = previous

    @contextmanager
    def relocate(self, path):
        self.relocation = path.resolve()
        try:
            yield
        finally:
            self.relocation = None

    def reject(self, event, path, reason):
        self.denied.append({'operation': event, 'path': str(path), 'reason': reason})
        raise ScopeViolation(reason)

    def check(self, event, path):
        self.checked += 1
        if event == 'os.rename' and path == self.relocation:
            return
        if not path.is_relative_to(self.root):
            self.reject(event, path, 'write outside the step scratch')
        names = {part.casefold() for part in path.relative_to(self.root).parts}
        protected = (path.is_relative_to(self.store) or bool(names & _PROTECTED)
                     or path.suffix.casefold() in {'.md', '.key', '.slip'})
        if protected and not any(path == permitted or (subtree and path.is_relative_to(permitted))
                                 for permitted, subtree in self.allowed):
            self.reject(event, path, 'harness write to a protected artifact')

    def check_target(self, command, path):
        if not path.resolve().is_relative_to(self.root):
            self.reject(command, path, 'product write target outside the step scratch')
