"""Private, atomic publication of provisioned seat files."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
from uuid import UUID


class KeyFileInvalid(ValueError):
    def __init__(self):
        super().__init__('key_file_invalid')


def boot_bytes(skill: str, seat_address: str, key_path: str, boot_relay_id: str) -> bytes:
    return (f'{skill}\n{seat_address}\nadt connect --key {shlex.quote(os.path.abspath(key_path))}\n'
            f'adt read {shlex.quote(boot_relay_id)}\nThis file grants no work authority.\n').encode()


@contextmanager
def _directory(path, *, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _id(value):
    if str(UUID(value)) != value:
        raise KeyFileInvalid()
    return value


def _make_dir(parent, name):
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    else:
        os.fsync(parent)


def seat_folder(root: str, project_id: str, seat_id: str) -> str:
    project, seat = _id(project_id), _id(seat_id)
    root = Path(root).resolve(strict=True)
    with _directory(root) as store, _directory('projects', parent=store) as projects:
        with _directory(project, parent=projects) as project_fd:
            _make_dir(project_fd, 'keys')
            with _directory('keys', parent=project_fd) as keys:
                _make_dir(keys, seat)
                with _directory(seat, parent=keys) as fd:
                    actual = os.fstat(fd)
                    if actual.st_uid != os.getuid() or stat.S_IMODE(actual.st_mode) != 0o700:
                        raise KeyFileInvalid()
    return str(root / 'projects' / project / 'keys' / seat)


def _regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def _read_file(path: str, limit: int) -> bytes | None:
    path = Path(path)
    try:
        with _directory(path.parent) as parent:
            before = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if not _regular(before):
                raise KeyFileInvalid()
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with open(fd, 'rb') as stream:
                actual = os.fstat(stream.fileno())
                if not _regular(actual) or not os.path.samestat(before, actual):
                    raise KeyFileInvalid()
                return stream.read(limit + 1)
    except FileNotFoundError:
        return None
    except OSError:
        raise KeyFileInvalid() from None


def publish_file(path: str, data: bytes) -> bool:
    path = Path(path)
    temporary = f'{path.name}.tmp-{secrets.token_hex(8)}'
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with _directory(path.parent) as parent:
        fd = os.open(temporary, flags, 0o600, dir_fd=parent)
        try:
            with open(fd, 'wb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, path.name, src_dir_fd=parent, dst_dir_fd=parent,
                        follow_symlinks=False)
            except FileExistsError:
                if not stat.S_ISREG(os.stat(path.name, dir_fd=parent,
                                            follow_symlinks=False).st_mode):
                    raise KeyFileInvalid() from None
                return False
            return True
        finally:
            os.unlink(temporary, dir_fd=parent)
            os.fsync(parent)


def read_key_secret(path: str, key_id: str) -> str | None:
    raw = _read_file(path, 97)
    if raw is None:
        return None
    prefix = b'adt-seat-key-v1 ' + _id(key_id).encode('ascii') + b' '
    if not raw.startswith(prefix) or not re.fullmatch(rb'[A-Za-z0-9_-]{43}\n', raw[len(prefix):]):
        raise KeyFileInvalid()
    return raw[len(prefix):-1].decode('ascii')


def read_boot_file(path: str, expected: bytes) -> bytes | None:
    return _read_file(path, len(expected))


def delete_occupant_files(root: str, project_id: str, seat_id: str, key_id: str) -> None:
    project, seat, key = _id(project_id), _id(seat_id), _id(key_id)
    root = Path(root).resolve(strict=True)
    try:
        with _directory(root) as store, _directory('projects', parent=store) as projects:
            with _directory(project, parent=projects) as project_fd, _directory('keys', parent=project_fd) as keys:
                with _directory(seat, parent=keys) as folder:
                    for suffix in ('.key', '.boot'):
                        try:
                            os.unlink(key + suffix, dir_fd=folder)
                        except FileNotFoundError:
                            pass
                    os.fsync(folder)
    except FileNotFoundError:
        pass
