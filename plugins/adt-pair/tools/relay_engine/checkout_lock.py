"""Per-checkout lock and keys anchored to the held Git common directory."""

from dataclasses import dataclass
import errno
import fcntl
import os
import stat
import time
from typing import Callable
import uuid

from . import paths


_ID_FILE = 'adt-checkout-id'
_POLL_NS = 10_000_000


class CheckoutBusy(Exception):
    """The checkout lock could not be taken by its deadline."""


@dataclass(frozen=True)
class HeldCheckout:
    fd: int
    dev: int
    ino: int

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        os.close(self.fd)


def hold(git_common_dir: str, *, timeout_ns: int = 10_000_000_000,
         monotonic_ns: Callable[[], int] = time.monotonic_ns) -> HeldCheckout:
    """Take the exclusive lock; transfer ownership of the descriptor on success."""
    fd = os.open(git_common_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        deadline = monotonic_ns() + timeout_ns
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                remaining = deadline - monotonic_ns()
                if remaining <= 0:
                    raise CheckoutBusy(git_common_dir) from None
                time.sleep(min(_POLL_NS, remaining) / 1_000_000_000)
                if monotonic_ns() >= deadline:
                    raise CheckoutBusy(git_common_dir) from None
            else:
                identity = os.fstat(fd)
                return HeldCheckout(fd, identity.st_dev, identity.st_ino)
    except BaseException:
        os.close(fd)
        raise


def _is_checkout_id(text: str) -> bool:
    if len(text) != 36 or not text.isascii():
        return False
    try:
        return text == str(uuid.UUID(text))
    except ValueError:
        return False


def read_checkout_id(held: HeldCheckout) -> str | None:
    """Read a well-formed checkout id through the held directory."""
    try:
        fd = os.open(_ID_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=held.fd)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ELOOP):
            return None
        raise
    with open(fd, 'rb') as id_file:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        raw = id_file.read(38)
    if len(raw) != 37 or raw[-1:] != b'\n':
        return None
    try:
        text = raw[:-1].decode('ascii')
    except UnicodeDecodeError:
        return None
    return text if _is_checkout_id(text) else None


def write_checkout_id(held: HeldCheckout, checkout_id: str) -> None:
    """Replace the key atomically and durably relative to the held directory."""
    if not _is_checkout_id(checkout_id):
        raise ValueError('checkout_id is not a UUID')
    temporary = f'.{_ID_FILE}-{uuid.uuid4().hex}'
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=held.fd)
    try:
        with open(fd, 'wb') as id_file:
            os.fchmod(fd, 0o644)
            id_file.write((checkout_id + '\n').encode('ascii'))
            id_file.flush()
            paths._fdatasync(fd)
        os.rename(temporary, _ID_FILE, src_dir_fd=held.fd, dst_dir_fd=held.fd)
        os.fsync(held.fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=held.fd)
        except FileNotFoundError:
            pass


def delete_checkout_id(held: HeldCheckout) -> bool:
    """Delete the key from the held directory if it exists."""
    try:
        os.unlink(_ID_FILE, dir_fd=held.fd)
    except FileNotFoundError:
        return False
    os.fsync(held.fd)
    return True
