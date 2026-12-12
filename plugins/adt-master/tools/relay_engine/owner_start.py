"""Cold operator proof for one selected Store and one native direct child."""
from collections.abc import Callable, Mapping
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import secrets
import select
import signal
import socket
import sqlite3
import stat
import tempfile
from threading import Lock
import time
from typing import NamedTuple
from uuid import UUID, uuid4

from relay_engine import approval_seal, approvals, errors, jcs, lifecycle_paths, operator_terminal, store_layout, strings


_WINDOW_NS = 120_000_000_000
_MAX_NS = 2**63 - 1
_MAX_NATIVE_ID = 2**64 - 1
_MAX_FRAME = 16 * 1024
_IO_SECONDS = 2
_START_SECONDS = 15
_DECIMAL = re.compile(r'0|[1-9][0-9]*')
_HEX_VALUE = re.compile(r'[0-9a-f]{64}')
_clock_ns = time.monotonic_ns


class StartupRefused(ValueError):
    def __init__(self, reason: str, *, detail: Mapping[str, object] | None = None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class _InitializeStoreExists(StartupRefused):
    """The valid initialize selection targets an existing Store path."""


class _BirthStoreReverted(StartupRefused):
    """The first pointer cannot bind the new Store to this project ID."""


class NativeIdentity(NamedTuple):
    pid: int
    birth: str
    boot: str

    @classmethod
    def read(cls, pid: int):
        try:
            return cls(pid, *lifecycle_paths._native_identity(pid))
        except (ValueError, OSError, IndexError) as error:
            raise StartupRefused('startup_owner') from error

    @classmethod
    def current(cls):
        return cls.read(os.getpid())


@dataclass(frozen=True)
class StartSelection:
    root: Path
    identity: tuple[int, int]
    store: str
    project: str
    initialize: bool
    project_name: str | None
    bridge_port: int | None

    @classmethod
    def checked(cls, root, store: str, project: str, *, initialize: bool = False,
                project_name: str | None = None, bridge_port: int | None = None):
        try:
            root = Path(root).resolve()
            selection = cls(root, _selection_identity(root, initialize), store, project,
                            initialize, project_name, bridge_port)
            _selection_args(selection)
            if initialize and (root.exists() or root.is_symlink()):
                raise _InitializeStoreExists('startup_selection')
            return selection
        except _InitializeStoreExists:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            raise StartupRefused('startup_selection') from error


def _production_root():
    root = store_layout.production_root()
    return root.parent.resolve() / root.name


@dataclass(frozen=True)
class IsolatedSelection:
    root: Path
    seal_root: Path
    project: str
    initialize: bool
    project_name: str | None
    bridge_port: int | None = None


def _isolated_seal_root(value, root, workspace_fd):
    raw = os.fspath(value)
    seal_root = Path(raw)
    production = approval_seal.production_root()
    production_paths = (production, production.resolve())
    if (not seal_root.is_absolute() or raw != str(seal_root) or seal_root.parent != root.parent
            or seal_root.name in ('', '.', '..') or seal_root == root or not raw.isprintable()
            or len(os.fsencode(seal_root)) > 1024
            or any(seal_root.is_relative_to(prod) or prod.is_relative_to(seal_root)
                   for prod in production_paths)):
        raise StartupRefused('startup_selection')
    try:
        leaf = os.stat(seal_root.name, dir_fd=workspace_fd, follow_symlinks=False)
    except FileNotFoundError:
        if any(approval_seal._case_variant_leaf(seal_root, other)
               for other in (root, *production_paths)):
            raise StartupRefused('startup_selection') from None
        return seal_root
    if stat.S_ISLNK(leaf.st_mode):
        raise StartupRefused('startup_selection')
    for prod in production_paths:
        try:
            identity = prod.lstat()
        except FileNotFoundError:
            continue
        if os.path.samestat(leaf, identity):
            raise StartupRefused('startup_selection')
    try:
        store = os.stat(root.name, dir_fd=workspace_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if os.path.samestat(leaf, store):
            raise StartupRefused('startup_selection')
    return seal_root


def isolated_selection(root, project, *, seal_root, initialize, project_name,
                       bridge_port=None) -> IsolatedSelection:
    try:
        if bridge_port is not None and (type(bridge_port) is not int or not 0 <= bridge_port <= 65535):
            raise StartupRefused('startup_selection')
        raw = os.fspath(root)
        root = Path(raw)
        production = _production_root()
        if (not root.is_absolute() or raw != str(root) or not root.name
                or len(os.fsencode(root)) > 1024 or not str(root).isprintable()
                or root.resolve() != root or type(initialize) is not bool):
            raise StartupRefused('startup_selection')
        production_paths = (production, production.resolve())
        for prod in production_paths:
            if (root.parent == prod.parent or root == prod
                    or root in prod.parents or prod in root.parents):
                raise StartupRefused('startup_selection')
        store_layout._canonical_id(project)
        if (initialize and not store_layout._bounded_text(project_name)
                or not initialize and project_name is not None):
            raise StartupRefused('startup_selection')
        fd = os.open(root.parent, store_layout._DIRECTORY)
        try:
            workspace = os.fstat(fd)
            if (workspace.st_uid != os.geteuid() or stat.S_IMODE(workspace.st_mode) != 0o700
                    or not os.path.samestat(workspace, root.parent.lstat())
                    or any(os.path.samestat(workspace, prod.parent.stat())
                           for prod in production_paths)):
                raise StartupRefused('startup_selection')
            try:
                leaf = os.stat(root.name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                if not initialize:
                    raise
            else:
                if initialize:
                    raise StartupRefused('startup_selection')
                identity = _selection_identity(root, False)
                if identity != store_layout._inode(leaf):
                    raise StartupRefused('startup_selection')
                try:
                    production_identity = store_layout._inode(production.stat())
                except FileNotFoundError:
                    pass
                else:
                    if identity == production_identity:
                        raise StartupRefused('startup_selection')
            seal_root = _isolated_seal_root(seal_root, root, fd)
            if not os.path.samestat(workspace, root.parent.lstat()) or root.resolve() != root:
                raise StartupRefused('startup_selection')
        finally:
            os.close(fd)
    except (OSError, ValueError, RuntimeError, TypeError, store_layout.LayoutFault) as error:
        raise StartupRefused('startup_selection') from error
    return IsolatedSelection(root, seal_root, project, initialize, project_name, bridge_port)


def _selection_identity(root: Path, initialize: bool):
    path = root.parent if initialize else root
    try:
        fd = os.open(path, store_layout._DIRECTORY)
        try:
            actual, visible = os.fstat(fd), path.lstat()
            if not os.path.samestat(actual, visible):
                raise StartupRefused('startup_selection')
            if not initialize:
                return store_layout._owned_inode(actual, directory=True)
            if (actual.st_uid != os.geteuid() or actual.st_mode & 0o022
                    or not stat.S_ISDIR(visible.st_mode)):
                raise StartupRefused('startup_selection')
            return store_layout._inode(actual)
        finally:
            os.close(fd)
    except (OSError, store_layout.LayoutFault) as error:
        raise StartupRefused('startup_selection') from error


def _decimal(value, ceiling: int, reason: str) -> int:
    if type(value) is not str or len(value) > len(str(ceiling)) or not _DECIMAL.fullmatch(value):
        raise StartupRefused(reason)
    number = int(value)
    if number > ceiling:
        raise StartupRefused(reason)
    return number


def _selection_args(selection: StartSelection):
    root = selection.root
    try:
        store_layout._canonical_id(selection.store)
        store_layout._canonical_id(selection.project)
        if (not isinstance(root, Path) or root != _production_root()
                or root.resolve() != root or not root.name or len(os.fsencode(root)) > 1024
                or not str(root).isprintable() or type(selection.initialize) is not bool):
            raise StartupRefused('startup_selection')
        port = selection.bridge_port
        if port is not None and (type(port) is not int or not 0 <= port <= 65535):
            raise StartupRefused('startup_selection')
        name = selection.project_name
        if (selection.initialize and not store_layout._bounded_text(name)
                or not selection.initialize and name is not None):
            raise StartupRefused('startup_selection')
        identity = selection.identity
        if (type(identity) is not tuple or len(identity) != 2
                or any(type(part) is not int or not 0 <= part <= _MAX_NATIVE_ID for part in identity)
                or not identity[1]):
            raise StartupRefused('startup_selection')
    except (OSError, ValueError, RuntimeError, TypeError) as error:
        raise StartupRefused('startup_selection') from error
    return {
        'intent': 'initialize' if selection.initialize else 'restart',
        'root': str(root),
        'identity': [str(part) for part in identity],
        'leaf': root.name if selection.initialize else None,
        'store': selection.store,
        'project': selection.project,
        'project_name': name,
        'bridge_port': port,
    }


def _clock_bounds(arguments):
    issued = _decimal(arguments.get('issued_monotonic_ns'), _MAX_NS, 'startup_clock')
    expires = _decimal(arguments.get('expires_monotonic_ns'), _MAX_NS, 'startup_clock')
    if issued + _WINDOW_NS != expires:
        raise StartupRefused('startup_clock')
    return issued, expires


def _require_window(arguments):
    issued, expires = _clock_bounds(arguments)
    _require_interval(issued, expires)
    return issued, expires


def _require_interval(issued, expires):
    now = _clock_ns()
    if type(now) is not int or not issued <= now < expires:
        raise StartupRefused('startup_expired')


def startup_act(selection: StartSelection) -> str:
    if selection.initialize:
        return (f'Initialize Store {selection.root} and start project '
                f'{selection.project_name} ({selection.project})')
    return f'Start Store {selection.root}, project {selection.project}'


def _verify(message, signature):
    try:
        operator_terminal._verify_signature(message, signature)
    except operator_terminal.OperatorCheckRefused as error:
        raise StartupRefused(error.reason) from error


@dataclass
class _StartupUses:
    birth: bool = False
    launch: bool = False
    offered: bool = False
    child: object = None
    lock: Lock = field(default_factory=Lock)


@dataclass(frozen=True)
class SignedStartup:
    selection: StartSelection
    owner: NativeIdentity
    value: bytes
    message: bytes
    signature: bytes
    _context: bytes = field(repr=False)
    _uses: _StartupUses = field(default_factory=_StartupUses, init=False, repr=False, compare=False)

    @property
    def arguments(self):
        # Return a fresh object so no callback can change the signed context.
        return json.loads(self._context)

    def _live_owner(self):
        if NativeIdentity.current() != self.owner:
            raise StartupRefused('startup_owner')

    def _live_selection(self):
        if _selection_identity(self.selection.root, self.selection.initialize) != self.selection.identity:
            raise StartupRefused('startup_selection')

    def consume_birth(self, consume: Callable[[], object]):
        with self._uses.lock:
            if not self.selection.initialize or self._uses.birth or self._uses.launch:
                raise StartupRefused('startup_used')
            self._live_owner()
            self._live_selection()
            self._require_unexpired()
            self._uses.birth = True
        return consume()

    def consume_production_birth(self, canonical_root: Path, store: str, project: str,
                                 parent_identity: tuple[int, int]) -> None:
        selection = self.selection
        if (type(parent_identity) is not tuple or len(parent_identity) != 2
                or any(type(part) is not int for part in parent_identity)
                or not isinstance(canonical_root, Path) or canonical_root.name != selection.root.name
                or (canonical_root, store, project, parent_identity)
                != (selection.root, selection.store, selection.project, selection.identity)):
            raise store_layout.LayoutFault('birth-unproved')
        try:
            self.consume_birth(lambda: None)
        except StartupRefused as error:
            if error.reason == 'startup_expired':
                raise
            raise store_layout.LayoutFault('birth-unproved') from error

    def spawn(self, spawn: Callable[[], object]):
        with self._uses.lock:
            if self._uses.launch:
                raise StartupRefused('startup_used')
            self._live_owner()
            self._live_selection()
            self._require_unexpired()
            self._uses.launch = True
        child = spawn()
        with self._uses.lock:
            self._uses.child = child
        return child

    def _require_unexpired(self):
        _require_window(self.arguments)


@dataclass(frozen=True)
class VerifiedStartup:
    selection: StartSelection
    owner: NativeIdentity
    issued_monotonic_ns: int
    expires_monotonic_ns: int

    def recheck_before_arm(self):
        _require_live_parent(self.owner)
        _require_interval(self.issued_monotonic_ns, self.expires_monotonic_ns)


def authorize_owner_start(selection: StartSelection, owner: NativeIdentity, *,
                          prove: Callable[[bytes], bytes], show: Callable[[str], None]) -> SignedStartup:
    arguments = _selection_args(selection)
    if NativeIdentity.current() != owner:
        raise StartupRefused('startup_owner')
    if (_selection_identity(selection.root, selection.initialize) != selection.identity
            or selection.initialize and (selection.root.exists() or selection.root.is_symlink())):
        raise StartupRefused('startup_selection')
    issued = _clock_ns()
    if type(issued) is not int or not 0 <= issued <= _MAX_NS - _WINDOW_NS:
        raise StartupRefused('startup_clock')
    arguments.update(owner_pid=owner.pid, owner_birth=owner.birth, owner_boot=owner.boot,
                     issued_monotonic_ns=str(issued), expires_monotonic_ns=str(issued + _WINDOW_NS))
    value = secrets.token_bytes(32)
    context = jcs.jcs_encode(arguments)
    message = operator_terminal.build_message('engine_start', arguments, store_id=selection.store, value=value)
    show(startup_act(selection))
    signature = prove(message)
    _verify(message, signature)
    if NativeIdentity.current() != owner:
        raise StartupRefused('startup_owner')
    _require_window(arguments)
    return SignedStartup(selection, owner, value, message, signature, context)


@contextmanager
def startup_listener():
    # Use the native local temp base, independent of the selected Store.
    # A short path fits sockaddr_un's smaller Darwin limit.
    with tempfile.TemporaryDirectory(prefix='adt-start-', dir='/tmp') as directory:
        path = Path(directory) / 's'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(os.fspath(path))
            listener.listen(1)
            yield listener, path


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if not math.isfinite(remaining) or remaining <= 0:
        raise StartupRefused('startup_timeout')
    return remaining


def _startup_readable(channel, deadline, check):
    while True:
        if check is not None:
            check()
        remaining = _remaining(deadline)
        if select.select([channel], [], [], min(remaining, 0.05) if check else remaining)[0]:
            return


def _receive(channel, count, deadline, check=None):
    data = bytearray()
    while len(data) < count:
        if check is not None:
            _startup_readable(channel, deadline, check)
        channel.settimeout(_remaining(deadline))
        chunk = channel.recv(count - len(data))
        if not chunk:
            raise StartupRefused('startup_frame')
        data.extend(chunk)
    return bytes(data)


def _read_frame(channel, deadline, check=None):
    length = int.from_bytes(_receive(channel, 4, deadline, check), 'big')
    if not 0 < length <= _MAX_FRAME:
        raise StartupRefused('startup_frame')
    encoded = _receive(channel, length, deadline, check)
    data = json.loads(encoded)
    if type(data) is not dict or jcs.jcs_encode(data) != encoded:
        raise StartupRefused('startup_frame')
    return data


def _send_frame(channel, frame, deadline):
    body = jcs.jcs_encode(frame)
    if len(body) > _MAX_FRAME:
        raise StartupRefused('startup_frame')
    channel.settimeout(_remaining(deadline))
    channel.sendall(len(body).to_bytes(4, 'big') + body)


def _peer(channel):
    try:
        return lifecycle_paths._peer_pid(channel)
    except (OSError, ValueError) as error:
        raise StartupRefused('startup_peer') from error


def _require_child(channel, child):
    if child.poll() is not None or _peer(channel) != child.pid:
        raise StartupRefused('startup_peer')
    return NativeIdentity.read(child.pid)


def offer_child_start(listener, child, attempt: SignedStartup, *, deadline: float, check=None):
    """Bind and answer one verified child challenge. The caller owns the returned channel."""
    peer = None
    try:
        with attempt._uses.lock:
            if attempt._uses.offered:
                raise StartupRefused('startup_used')
            if child is None or attempt._uses.child is not child:
                raise StartupRefused('startup_peer')
            attempt._live_owner()
            # Claim the response slot before any blocking I/O. Any failed
            # exchange also requires a new operator attempt.
            attempt._uses.offered = True
        _startup_readable(listener, deadline, check)
        listener.settimeout(_remaining(deadline))
        peer, _ = listener.accept()
        native_child = _require_child(peer, child)
        listener.close()
        challenge = _read_frame(peer, deadline, check)
        nonce = challenge.get('nonce')
        if set(challenge) != {'nonce'} or type(nonce) is not str or not _HEX_VALUE.fullmatch(nonce):
            raise StartupRefused('startup_frame')
        if _require_child(peer, child) != native_child:
            raise StartupRefused('startup_peer')
        if check is not None:
            check()
        _send_frame(peer, {'nonce': nonce, 'arguments': attempt.arguments,
                           'value': attempt.value.hex(), 'signature': attempt.signature.hex()}, deadline)
        accepted, peer = peer, None
        return accepted
    except TimeoutError as error:
        raise StartupRefused('startup_timeout') from error
    except (OSError, ValueError, TypeError, RecursionError) as error:
        if isinstance(error, StartupRefused):
            raise
        raise StartupRefused('startup_frame') from error
    finally:
        listener.close()
        if peer is not None:
            peer.close()


def _signed_selection(arguments):
    try:
        root = Path(arguments['root'])
        encoded_identity = arguments['identity']
        if type(encoded_identity) is not list or len(encoded_identity) != 2:
            raise StartupRefused('startup_selection')
        identity = tuple(_decimal(part, _MAX_NATIVE_ID, 'startup_selection')
                         for part in encoded_identity)
        selection = StartSelection(root, identity, arguments['store'], arguments['project'],
                                   arguments['intent'] == 'initialize', arguments['project_name'],
                                   arguments['bridge_port'])
    except (KeyError, TypeError) as error:
        raise StartupRefused('startup_selection') from error
    expected = _selection_args(selection)
    if (set(arguments) != expected.keys() | {'owner_pid', 'owner_birth', 'owner_boot',
                                             'issued_monotonic_ns', 'expires_monotonic_ns'}
            or any(arguments[key] != value for key, value in expected.items())):
        raise StartupRefused('startup_selection')
    return selection


def _require_live_parent(owner):
    if (os.getppid() != owner.pid or NativeIdentity.read(owner.pid) != owner
            or os.getppid() != owner.pid):
        raise StartupRefused('startup_peer')


def _verify_child(channel, require_selection, *, deadline):
    try:
        owner_pid = _peer(channel)
        if owner_pid <= 1 or owner_pid != os.getppid():
            raise StartupRefused('startup_peer')
        owner = NativeIdentity.read(owner_pid)
        nonce = secrets.token_hex(32)
        _send_frame(channel, {'nonce': nonce}, deadline)
        proof = _read_frame(channel, deadline)
        if set(proof) != {'nonce', 'arguments', 'value', 'signature'} or proof['nonce'] != nonce:
            raise StartupRefused('startup_frame')
        arguments, value, signature = proof['arguments'], proof['value'], proof['signature']
        if (type(arguments) is not dict or type(value) is not str or not _HEX_VALUE.fullmatch(value)
                or type(signature) is not str or not re.fullmatch(r'(?:[0-9a-f]{2}){1,4096}', signature)):
            raise StartupRefused('startup_frame')
        selection = _signed_selection(arguments)
        if (type(arguments['owner_pid']) is not int
                or (arguments['owner_pid'], arguments['owner_birth'], arguments['owner_boot']) != owner):
            raise StartupRefused('startup_owner')
        message = operator_terminal.build_message('engine_start', arguments, store_id=selection.store,
                                                  value=bytes.fromhex(value))
        _verify(message, bytes.fromhex(signature))
        require_selection(selection)
        if _peer(channel) != owner_pid:
            raise StartupRefused('startup_peer')
        _require_live_parent(owner)
        _remaining(deadline)
        return VerifiedStartup(selection, owner, *_require_window(arguments))
    except TimeoutError as error:
        raise StartupRefused('startup_timeout') from error
    except (OSError, ValueError, TypeError, RecursionError) as error:
        if isinstance(error, StartupRefused):
            raise
        raise StartupRefused('startup_frame') from error


def verify_child_start(channel: socket.socket, selection: StartSelection, *,
                       deadline: float) -> VerifiedStartup:
    def require_selection(signed):
        if signed != selection or _selection_identity(signed.root, signed.initialize) != signed.identity:
            raise StartupRefused('startup_selection')

    return _verify_child(channel, require_selection, deadline=deadline)


def verify_service_start(path, guard, idle, bridge_port):
    """Correlate signed startup with the private receipt and the held original lock."""
    deadline = time.monotonic() + _IO_SECONDS

    def require_selection(selection):
        expected = guard._root_identity
        if selection.initialize:
            expected = _selection_identity(selection.root, True)
        guard._current(idle)
        if ((selection.root, selection.store, selection.project, selection.bridge_port)
                != (guard._path, idle.store, idle.project, bridge_port)
                or selection.identity != expected or idle.root != guard._root_identity
                or idle.lock != guard.lock_identity):
            raise StartupRefused('startup_selection')

    channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        channel.settimeout(_remaining(deadline))
        channel.connect(path)
        verified = _verify_child(channel, require_selection, deadline=deadline)
        return verified, channel, deadline
    except BaseException as error:
        channel.close()
        if isinstance(error, OSError):
            raise StartupRefused('startup_peer') from error
        raise


@dataclass(frozen=True)
class ChildEpochWitness:
    root: tuple[int, int]
    lock: tuple[int, int]
    store: str
    project: str
    owner: store_layout._IncumbentOwner


def _epoch_frame(witness):
    return {'root': [str(part) for part in witness.root],
            'lock': [str(part) for part in witness.lock],
            'store': witness.store, 'project': witness.project, 'owner': asdict(witness.owner)}


def _epoch_ack(frame):
    return {'ack_epoch': sha256(jcs.jcs_encode(frame)).hexdigest()}


def witness_child_epoch(channel: socket.socket, idle: store_layout.IncumbentRecord,
                        owner: store_layout._IncumbentOwner, *, deadline: float) -> None:
    frame = _epoch_frame(ChildEpochWitness(idle.root, idle.lock, idle.store, idle.project, owner))
    try:
        _send_frame(channel, frame, deadline)
        if _read_frame(channel, deadline) != _epoch_ack(frame):
            raise StartupRefused('startup_witness')
    except (OSError, ValueError, TypeError, RecursionError) as error:
        raise StartupRefused('startup_witness') from error


def _epoch_identity(data):
    if type(data) is not list or len(data) != 2:
        raise StartupRefused('startup_witness')
    dev, ino = (_decimal(part, _MAX_NATIVE_ID, 'startup_witness') for part in data)
    if not ino:
        raise StartupRefused('startup_witness')
    return dev, ino


def read_child_epoch(channel: socket.socket, child, *, deadline: float,
                     idle: store_layout.IncumbentRecord | None = None, check=None) -> ChildEpochWitness:
    try:
        native = _require_child(channel, child)
        frame = _read_frame(channel, deadline, check)
        if set(frame) != {'root', 'lock', 'store', 'project', 'owner'}:
            raise StartupRefused('startup_witness')
        owner = store_layout._IncumbentOwner(**frame['owner'])
        witness = ChildEpochWitness(_epoch_identity(frame['root']), _epoch_identity(frame['lock']),
                                    store_layout._canonical_id(frame['store']),
                                    store_layout._canonical_id(frame['project']), owner)
        store_layout._canonical_id(owner.epoch)
        if (type(owner.pid) is not int or (owner.pid, owner.birth, owner.boot) != native
                or owner.notifier not in ('off', 'configured')
                or not store_layout._bounded_text(owner.runtime) or not Path(owner.runtime).is_absolute()):
            raise StartupRefused('startup_witness')
        if idle is not None and (witness.root, witness.lock, witness.store, witness.project) != (
                idle.root, idle.lock, idle.store, idle.project):
            raise StartupRefused('startup_witness')
        if _require_child(channel, child) != native:
            raise StartupRefused('startup_witness')
        if check is not None:
            check()
        _send_frame(channel, _epoch_ack(frame), deadline)
        return witness
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        raise StartupRefused('startup_witness') from error


@contextmanager
def _receipt_directory(root, *, create=False):
    home = root.parent
    try:
        with ExitStack() as stack:
            home_fd = os.open(home, store_layout._DIRECTORY)
            stack.callback(os.close, home_fd)
            ids = [(None, home, home_fd, store_layout._inode(os.fstat(home_fd)))]

            def check():
                for parent, name, fd, expected in ids:
                    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    opened = os.fstat(fd)
                    if (info.st_uid != os.geteuid() or info.st_mode & (0o022 if parent is None else 0o077)
                            or not stat.S_ISDIR(info.st_mode)
                            or store_layout._inode(info) != expected or not os.path.samestat(opened, info)):
                        raise StartupRefused('receipt-directory-unproved')

            for name in ('.adt-owner', 'receipts'):
                parent = ids[-1][2]
                created = False
                try:
                    fd = os.open(name, store_layout._DIRECTORY, dir_fd=parent)
                except FileNotFoundError:
                    if not create:
                        raise
                    check()
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=parent)
                    except FileExistsError:
                        pass
                    else:
                        created = True
                    fd = os.open(name, store_layout._DIRECTORY, dir_fd=parent)
                stack.callback(os.close, fd)
                identity = store_layout._owned_inode(os.fstat(fd), directory=True)
                if created:
                    os.fchmod(fd, 0o700)
                ids.append((parent, name, fd, identity))

            check()
            yield ids[-1][2], check
    except (OSError, store_layout.LayoutFault) as error:
        raise StartupRefused('receipt-directory-unproved') from error


def _receipt_name(root, project):
    value = os.fsencode(root) + b'\0' + store_layout._canonical_id(project).encode('ascii')
    return sha256(value).hexdigest() + '.receipt'


def _receipt_stat(directory, name):
    return store_layout._owned_inode(os.stat(name, dir_fd=directory, follow_symlinks=False))


def _read_receipt(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | store_layout._NOFOLLOW, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        identity = store_layout._owned_inode(os.fstat(fd))
        frame = stream.read(store_layout._IDLE_RECEIPT_LIMIT + 1)
        if (not 0 < len(frame) <= store_layout._IDLE_RECEIPT_LIMIT
                or _receipt_stat(directory, name) != identity):
            raise StartupRefused('receipt-unproved')
        return frame, identity


def _read_selected_receipt(root, project):
    with _receipt_directory(root) as (directory, check):
        try:
            name = _receipt_name(root, project)
            _require_receipt_settled(directory, name)
            frame, _ = _read_receipt(directory, name)
            _require_receipt_settled(directory, name)
        except FileNotFoundError as error:
            raise StartupRefused('receipt-missing') from error
        except (OSError, store_layout.LayoutFault) as error:
            raise StartupRefused('receipt-unproved') from error
        check()
        return frame


def _selected_frame(selection, frame):
    idle, proof = store_layout._decode_idle_receipt(frame)
    root_id = _selection_identity(selection.root, False)
    if ((idle.root, idle.store, idle.project) != (root_id, selection.store, selection.project)
            or (not selection.initialize and root_id != selection.identity)):
        raise StartupRefused('receipt-unproved')
    return idle, proof


def read_owner_receipt(selection: StartSelection) -> bytes:
    _selection_args(selection)
    frame = _read_selected_receipt(selection.root, selection.project)
    _selected_frame(selection, frame)
    return frame


def startable_projects(root, project_ids) -> tuple[str, ...] | None:
    """Check restart receipts under one guard without starting or changing the Store."""
    root = Path(root)
    if root != _production_root():
        return ()
    try:
        guard = store_layout.IncumbentGuard.acquire(root)
    except store_layout.LayoutFault as error:
        return None if error.cause == 'store-locked' else ()
    except OSError:
        return ()
    selected = []
    with guard:
        for project in project_ids:
            try:
                frame = _read_selected_receipt(root, project)
                record, _ = store_layout._decode_idle_receipt(frame)
                selection = StartSelection.checked(root, record.store, project)
                idle, proof = _selected_frame(selection, frame)
                guard.verify_idle(idle, proof)
            except (StartupRefused, store_layout.LayoutFault, OSError, ValueError):
                continue
            selected.append(project)
    return tuple(selected)


def _stage_receipt(directory, frame):
    temporary = uuid4().hex + '.tmp'
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | store_layout._NOFOLLOW,
                 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, 'wb') as stream:
            identity = store_layout._owned_inode(os.fstat(fd))
            stream.write(frame)
            stream.flush()
            os.fsync(fd)
        if _read_receipt(directory, temporary) != (frame, identity):
            raise StartupRefused('receipt-retention-unproved')
        return temporary, identity
    except BaseException:
        os.unlink(temporary, dir_fd=directory)
        raise


def _named_receipt(directory, name):
    try:
        return _receipt_stat(directory, name)
    except FileNotFoundError:
        return None


def _require_receipt_settled(directory, name):
    if _named_receipt(directory, name + '.pending') is not None:
        raise StartupRefused('receipt-retention-unproved')


def retain_owner_receipt(selection: StartSelection, frame: bytes, *, check_idle=None) -> None:
    _selection_args(selection)
    _selected_frame(selection, frame)
    _retain_selected_receipt(selection.root, selection.project, frame, check_idle=check_idle)


def _retain_selected_receipt(root, project, frame, *, check_idle):
    name = _receipt_name(root, project)
    pending = name + '.pending'
    with _receipt_directory(root) as (directory, check):
        candidate = backup = None
        try:
            _require_receipt_settled(directory, name)
            try:
                prior, prior_id = _read_receipt(directory, name)
            except FileNotFoundError:
                prior, prior_id = None, None
            candidate, identity = _stage_receipt(directory, frame)
            backup, _ = _stage_receipt(directory, frame if prior is None else prior)
            check()
            if _named_receipt(directory, name) != prior_id:
                raise StartupRefused('receipt-retention-unproved')
            os.replace(backup, pending, src_dir_fd=directory, dst_dir_fd=directory)
            backup = None
            # A failed restoration must leave the previous bytes in a named
            # artifact and prevent intake from trusting the new visible file.
            published = False
            try:
                os.fsync(directory)
                if check_idle is not None:
                    check_idle()
                os.replace(candidate, name, src_dir_fd=directory, dst_dir_fd=directory)
                candidate = None
                published = True
                os.fsync(directory)
                check()
                if _read_receipt(directory, name) != (frame, identity):
                    raise StartupRefused('receipt-retention-unproved')
                if check_idle is not None:
                    check_idle()
            except (OSError, ValueError, store_layout.LayoutFault):
                if published:
                    if _named_receipt(directory, name) != identity:
                        raise
                    if prior is not None:
                        os.replace(pending, name, src_dir_fd=directory, dst_dir_fd=directory)
                    else:
                        os.unlink(name, dir_fd=directory)
                        os.unlink(pending, dir_fd=directory)
                else:
                    os.unlink(pending, dir_fd=directory)
                os.fsync(directory)
                raise
            # The final receipt is already durable. A crash that resurrects
            # this marker fails closed on the next intake.
            os.unlink(pending, dir_fd=directory)
        except (OSError, ValueError, store_layout.LayoutFault) as error:
            raise StartupRefused('receipt-retention-unproved') from error
        finally:
            for temporary in (candidate, backup):
                if temporary is not None:
                    os.unlink(temporary, dir_fd=directory)


def _checked_receipt(selection, frame, *, retain=False):
    idle, proof = _selected_frame(selection, frame)
    with store_layout.IncumbentGuard.acquire(selection.root, expected_lock=idle.lock) as guard:
        guard.verify_idle(idle, proof)
        if retain:
            retain_owner_receipt(selection, frame, check_idle=lambda: guard._current(idle))
    return idle


def retain_child_retirement(selection, frame, witness):
    try:
        idle, proof = _selected_frame(selection, frame)
        evidence = json.loads(proof.evidence)
        if (proof.kind != 'retirement' or set(evidence) != {'arm', 'settlement_sha256', 'nonce'}
                or store_layout._canonical_frame(evidence) != proof.evidence
                or not _HEX_VALUE.fullmatch(evidence['settlement_sha256'])
                or not re.fullmatch(r'[0-9a-f]{32}', evidence['nonce'])):
            raise StartupRefused('retirement-unproved')
        arm = store_layout.IncumbentGuard._parse_record(store_layout._canonical_frame(evidence['arm']))
        if (arm.phase != 'armed' or proof.prior_epoch != witness.owner.epoch
                or (arm.root, arm.lock, arm.store, arm.project, arm.owner)
                != (witness.root, witness.lock, witness.store, witness.project, witness.owner)
                or (idle.root, idle.lock, idle.store, idle.project)
                != (witness.root, witness.lock, witness.store, witness.project)):
            raise StartupRefused('retirement-unproved')
        _checked_receipt(selection, frame, retain=True)
    except (OSError, ValueError, store_layout.LayoutFault, TypeError, KeyError, RecursionError) as error:
        raise StartupRefused('retirement-unproved') from error


def _first_birth_marker(record, owner):
    witness = ChildEpochWitness(record.root, record.lock, record.store, record.project, owner)
    return b'adt-first-birth-v1:' + sha256(jcs.jcs_encode(_epoch_frame(witness))).hexdigest().encode()


def _retain_first_birth(guard, idle, owner):
    # _create_new consumed the production claim before it created this lock.
    # Persist the epoch-bound witness before arm, without adding a Store member.
    guard._current(idle)
    fd = guard._lock_fd
    marker = _first_birth_marker(idle, owner)
    if os.fstat(fd).st_size or os.pwrite(fd, marker, 0) != len(marker):
        raise StartupRefused('birth-unproved')
    os.fsync(fd)


def _no_active_birth_project(guard, frame):
    from relay_engine import catalogue

    path = store_layout.catalogue_path(guard._path)
    try:
        identity = store_layout._sidecar_free_member(guard._root_fd, path.name)
    except FileNotFoundError:
        return guard._root_members() == {store_layout._INCUMBENT, store_layout._INCUMBENT_LOCK}
    with closing(store_layout._immutable_incumbent_read(path)) as conn:
        catalogue._require_matching(conn)
        if store_layout._row(conn, 'SELECT store_id, kind FROM catalogue_identity WHERE id=1') != (
                frame.store, 'production'):
            return False
        active = any(route.state == 'active' for route in store_layout.project_routes(conn))
    return not active and store_layout._sidecar_free_member(guard._root_fd, path.name) == identity


def _no_birth_restart_receipt(root, frame):
    with _receipt_directory(root) as (directory, check):
        names = set(os.listdir(directory))
        for name in names:
            if name.endswith('.pending'):
                return False
            if name.endswith('.receipt'):
                data, _ = _read_receipt(directory, name)
                idle, _ = store_layout._decode_idle_receipt(data)
                if idle.store == frame.store or idle.root == frame.root:
                    return False
        check()
        return names == set(os.listdir(directory))


def _report_cut_first_birth(root, show):
    try:
        with store_layout.IncumbentGuard.acquire(root) as guard:
            frame = guard.read()
            if frame.phase != 'armed':
                return
            marker = _first_birth_marker(frame, frame.owner)
            if os.pread(guard._lock_fd, len(marker) + 1, 0) != marker:
                return
            if not _no_active_birth_project(guard, frame) or not _no_birth_restart_receipt(root, frame):
                return
            guard._current(frame)
            # A cut before birth returns may leave empty receipt directories.
            # The next initialization can reuse them. Name only the Store.
            show(strings.render('engine-cut-first-birth-remedy', path=str(root)))
    except (OSError, ValueError, RuntimeError, sqlite3.Error, store_layout.LayoutFault, errors.EngineError):
        # Incomplete, unreadable or changing state cannot justify removal.
        return


def _materialize_selected_birth(guard, armed, selection, *, now_ms):
    try:
        guard._materialize_birth(armed, project_name=selection.project_name, now_ms=now_ms)
    except approvals.RecordsFault as error:
        # Only the first-pointer step can report this cause during materialization.
        if error.cause != 'authority.store-reverted':
            raise
        raise _BirthStoreReverted('birth-store-reverted') from error


def production_birth(selection, consume):
    """Use the separately reviewed Store provider when the joined package contains it."""
    if getattr(store_layout.IncumbentGuard, 'ACCEPTS_PRODUCTION_BIRTH', False) is not True:
        raise StartupRefused('birth-provider-unavailable')
    def clock_ms():
        return time.time_ns() // 1_000_000

    def discard_report(_report):
        # Only the serving service has a report consumer.
        pass

    create = store_layout.IncumbentGuard._create_new
    with ExitStack() as guard_lifetime:
        try:
            with approval_seal.install_for_root(approval_seal.production_root(),
                                                clock_ms=clock_ms, report=discard_report):
                guard, enrollment = create(selection.root, selection.store, selection.project, kind='production',
                                           consume_production_birth=consume)
                guard_lifetime.enter_context(guard)
                idle, _ = guard.enroll_new(enrollment)
                native = NativeIdentity.current()
                owner = store_layout._IncumbentOwner(str(uuid4()), *native, str(selection.root.parent), 'off')
                _retain_first_birth(guard, idle, owner)
                armed = guard.arm(idle, owner)
                _materialize_selected_birth(guard, armed, selection, now_ms=clock_ms())
        except approval_seal.SealUnusable as error:
            raise StartupRefused('birth-seal-unusable') from error
        except RuntimeError as error:
            if error.args != ('seal_already_installed',):
                raise
            raise StartupRefused('birth-seal-unusable') from error
        proof = guard._retirement_proof(armed, b'guarded first birth settled')
        idle = guard.retire(armed, proof)
        return store_layout._encode_idle_receipt(idle, proof)


def _isolated_birth(selection, store):
    def clock_ms():
        return time.time_ns() // 1_000_000

    with ExitStack() as guard_lifetime:
        try:
            with approval_seal.install_for_root(selection.seal_root, clock_ms=clock_ms,
                                                report=lambda *_: None):
                try:
                    guard, enrollment = store_layout.IncumbentGuard._create_new(
                        selection.root, store, selection.project, kind='isolated')
                except FileExistsError as error:
                    raise StartupRefused('startup_selection') from error
                guard_lifetime.enter_context(guard)
                idle, _ = guard.enroll_new(enrollment)
                native = NativeIdentity.current()
                owner = store_layout._IncumbentOwner(str(uuid4()), *native,
                                                     str(selection.root.parent), 'off')
                armed = guard.arm(idle, owner)
                _materialize_selected_birth(guard, armed, selection, now_ms=clock_ms())
        except approval_seal.SealUnusable as error:
            raise StartupRefused('birth-seal-unusable') from error
        except RuntimeError as error:
            if error.args != ('seal_already_installed',):
                raise
            raise StartupRefused('birth-seal-unusable') from error
        proof = guard._retirement_proof(armed, b'guarded first birth settled')
        idle = guard.retire(armed, proof)
        return store_layout._encode_idle_receipt(idle, proof)


def _isolated_restart(selection):
    frame = _read_selected_receipt(selection.root, selection.project)
    try:
        idle, proof = store_layout._decode_idle_receipt(frame)
        if (idle.root, idle.project) != (_selection_identity(selection.root, False), selection.project):
            raise StartupRefused('receipt-unproved')
        with store_layout.IncumbentGuard.acquire(selection.root, expected_lock=idle.lock) as guard:
            guard.verify_idle(idle, proof)
    except (OSError, ValueError, store_layout.LayoutFault) as error:
        raise StartupRefused('receipt-unproved') from error
    return frame, idle


class _OwnerStop:
    def __init__(self):
        self.signum = None
        self.forwarded_at = None

    def request(self, signum=signal.SIGTERM, _frame=None):
        if self.signum is None:
            self.signum = signum

    def forward(self, child):
        if self.signum is not None and self.forwarded_at is None and child.poll() is None:
            self.forwarded_at = time.monotonic()
            child.send_signal(self.signum)

    def require_running(self):
        if self.signum is not None:
            raise StartupRefused('startup-stopped')


@contextmanager
def _owner_stop():
    stop = _OwnerStop()
    with ExitStack() as signals:
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(signum, stop.request)
            signals.callback(signal.signal, signum, previous)
        yield stop


def _retirement_detail(branch, status, stop, now, exited_at=None):
    return {
        'branch': branch,
        'child_exit_status': 'running' if status is None else status,
        'seconds_since_exit': None if exited_at is None else now - exited_at,
        'seconds_since_forwarded_stop': None if stop.forwarded_at is None else now - stop.forwarded_at,
        'stop_requested': stop.signum is not None,
    }


def _collect_retirement(child, retirement, stop):
    return _read_retirement(child, retirement, stop, bytearray())


def _read_retirement(child, retirement, stop, data):
    status = None
    exited_at = None
    eof = False
    while status is None or not eof:
        stop.forward(child)
        status = child.poll()
        now = time.monotonic()
        if status is not None and exited_at is None:
            exited_at = now
        if exited_at is not None and now >= exited_at + _IO_SECONDS:
            raise StartupRefused('retirement-incomplete', detail=_retirement_detail(
                'receipt-eof-timeout', status, stop, now, exited_at))
        if stop.forwarded_at is not None and now >= stop.forwarded_at + 6:
            raise StartupRefused('retirement-incomplete', detail=_retirement_detail(
                'forwarded-stop-timeout', status, stop, now, exited_at))
        if eof:
            time.sleep(0.05)
        elif select.select([retirement], [], [], 0.05)[0]:
            part = os.read(retirement, store_layout._IDLE_RECEIPT_LIMIT + 1 - len(data))
            data.extend(part)
            eof = not part
            if len(data) > store_layout._IDLE_RECEIPT_LIMIT:
                raise StartupRefused('retirement-incomplete', detail=_retirement_detail(
                    'receipt-oversize', status, stop, now, exited_at))
    if status != 0:
        raise StartupRefused('retirement-incomplete', detail=_retirement_detail(
            'child-nonzero-exit', status, stop, now, exited_at))
    if not data:
        raise StartupRefused('retirement-incomplete', detail=_retirement_detail(
            'receipt-empty', status, stop, now, exited_at))
    return bytes(data)


def _reap_failed_start(child, stop):
    stop.request()
    stop.forward(child)
    deadline = time.monotonic() + 5
    while child.poll() is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            child.kill()
            child.wait()
            return
        time.sleep(min(0.05, remaining))


def _run_child(attempt, frame, idle, launch, stop):
    from relay_engine.api_service import _write_private_frame

    selection = attempt.selection
    command = ['engine', 'serve', '--store-root', str(selection.root)]
    if selection.bridge_port is not None:
        command += ['--bridge-port', str(selection.bridge_port)]
    with startup_listener() as (listener, path), ExitStack() as pipes:
        idle_read, idle_write = os.pipe()
        idle_input = pipes.enter_context(os.fdopen(idle_read, 'rb', buffering=0))
        idle_output = pipes.enter_context(os.fdopen(idle_write, 'wb', buffering=0))
        retire_read, retire_write = os.pipe()
        retirement = pipes.enter_context(os.fdopen(retire_read, 'rb', buffering=0))
        retire_output = pipes.enter_context(os.fdopen(retire_write, 'wb', buffering=0))
        environment = dict(os.environ, ADT_PRIVATE_IDLE_FD=str(idle_read),
                           ADT_PRIVATE_RETIREMENT_FD=str(retire_write), ADT_PRIVATE_START_SOCKET=str(path))

        def spawn():
            stop.require_running()
            return launch(command, env=environment, pass_fds=(idle_read, retire_write),
                          start_new_session=True)

        child = attempt.spawn(spawn)

        def check_starting():
            stop.forward(child)
            stop.require_running()

        idle_input.close()
        retire_output.close()
        deadline = time.monotonic() + _START_SECONDS
        try:
            check_starting()
            try:
                _write_private_frame(os.dup(idle_write), frame, deadline)
            finally:
                idle_output.close()
            with offer_child_start(listener, child, attempt, deadline=deadline, check=check_starting) as peer:
                witness = read_child_epoch(peer, child, deadline=deadline, idle=idle, check=check_starting)
            return _collect_retirement(child, retirement.fileno(), stop), witness
        except (OSError, ValueError, store_layout.LayoutFault) as error:
            status = child.poll()
            inner = error if isinstance(error, StartupRefused) else None
            if inner is not None and inner.detail is not None:
                detail = inner.detail
            else:
                now = time.monotonic()
                detail = _retirement_detail('start-path-error', status, stop, now)
                detail['error_type'] = type(error).__name__
                if inner is not None:
                    detail['inner_reason'] = inner.reason
            if status is None:
                _reap_failed_start(child, stop)
            raise StartupRefused('retirement-incomplete', detail=detail) from error


def run_owner(root, project, *, initialize, project_name, bridge_port, authorize,
              launch, birth_provider=production_birth, show):
    root = Path(root)
    if root != _production_root():
        raise StartupRefused('startup_selection')
    if initialize != (project_name is not None):
        raise StartupRefused('startup_selection')
    store_layout._canonical_id(project)
    with _owner_stop() as stop:
        if initialize:
            with _receipt_directory(root, create=True):
                pass
            store = str(uuid4())
        else:
            frame = _read_selected_receipt(root, project)
            store = store_layout._decode_idle_receipt(frame)[0].store
        try:
            selection = StartSelection.checked(root, store, project, initialize=initialize,
                                               project_name=project_name, bridge_port=bridge_port)
        except _InitializeStoreExists:
            _report_cut_first_birth(root, show)
            raise
        if not initialize:
            idle = _checked_receipt(selection, frame)
        stop.require_running()
        attempt = authorize(selection)
        if attempt.selection != selection:
            raise StartupRefused('startup_selection')
        stop.require_running()
        if initialize:
            def consume(canonical_root, store, project, parent_identity):
                stop.require_running()
                attempt.consume_production_birth(canonical_root, store, project, parent_identity)

            try:
                frame = birth_provider(selection, consume)
            except _BirthStoreReverted:
                show(strings.render('engine-birth-store-reverted-remedy',
                                    project=selection.project, path=str(selection.root)))
                return 1
            idle = _checked_receipt(selection, frame, retain=True)
        stop.require_running()
        frame, witness = _run_child(attempt, frame, idle, launch, stop)
        retain_child_retirement(selection, frame, witness)
        show('The Store stopped cleanly and its verified restart receipt was retained.')
        return 0


@dataclass(frozen=True)
class IsolatedWitness:
    idle: tuple
    owner: store_layout._IncumbentOwner


def _idle_tuple(record):
    return record.root, record.lock, record.store, record.project


def _require_selected_route(conn, project):
    active = tuple(route.project_id for route in store_layout.project_routes(conn)
                   if route.state == 'active')
    if active != (project,):
        raise StartupRefused('startup_project_routes', detail={'active_projects': active})


def _prepare_isolated_launch(selection, frame, *, retain):
    from relay_engine import catalogue, errors

    idle, proof = store_layout._decode_idle_receipt(frame)
    if (idle.root, idle.project) != (_selection_identity(selection.root, False), selection.project):
        raise StartupRefused('receipt-unproved')
    with store_layout.IncumbentGuard.acquire(selection.root, expected_lock=idle.lock) as guard:
        guard.verify_idle(idle, proof)
        before = guard._member_identities(idle.project)
        try:
            path = store_layout.catalogue_path(selection.root)
            with closing(store_layout._immutable_incumbent_read(path)) as conn:
                catalogue._require_matching(conn)
                _require_selected_route(conn, idle.project)
        except (sqlite3.Error, errors.EngineError) as error:
            raise StartupRefused('startup_project_routes') from error
        guard._current(idle)
        if guard._member_identities(idle.project) != before:
            raise StartupRefused('startup_project_routes')
        if retain:
            _retain_selected_receipt(selection.root, selection.project, frame,
                                     check_idle=lambda: guard._current(idle))
    return idle


def _isolated_ready_path(fd, child, stop, deadline):
    data = bytearray()
    limit = 4096
    while len(data) < limit:
        stop.forward(child)
        stop.require_running()
        if not select.select([fd], [], [], min(0.05, _remaining(deadline)))[0]:
            continue
        chunk = os.read(fd, limit - len(data))
        if not chunk:
            break
        data.extend(chunk)
        if b'\n' in data:
            raw = bytes(data[:-1])
            path = Path(os.fsdecode(raw))
            if (data.count(b'\n') == 1 and data.endswith(b'\n') and path.is_absolute()
                    and path.name == 'ready.json' and str(path).isprintable()
                    and os.fsencode(path) == raw and path.resolve() == path):
                return path
            break
    raise StartupRefused('startup_ready')


def _observe_isolated(child, native, idle, path, deadline, notifier):
    from relay_engine import api_client, version

    folder = path.parent
    endpoint = str(folder / 'api.sock')
    fd = os.open(folder, store_layout._DIRECTORY)
    try:
        directory = os.fstat(fd)
        if (not os.path.samestat(directory, folder.lstat()) or directory.st_uid != os.geteuid()
                or stat.S_IMODE(directory.st_mode) != 0o700):
            raise StartupRefused('startup_ready')

        def members():
            if not os.path.samestat(directory, folder.lstat()):
                raise StartupRefused('startup_ready')
            ready_stat = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
            sock_stat = os.stat('api.sock', dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISSOCK(sock_stat.st_mode) or sock_stat.st_uid != os.geteuid():
                raise StartupRefused('startup_ready')
            return store_layout._owned_inode(ready_stat), store_layout._inode(sock_stat)

        before = members()
        ready_fd = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | store_layout._NOFOLLOW, dir_fd=fd)
        try:
            if store_layout._owned_inode(os.fstat(ready_fd)) != before[0]:
                raise StartupRefused('startup_ready')
            ready = api_client.read_ready_file(str(path))
        finally:
            os.close(ready_fd)
        registry, schema = api_client._registry_and_digest()
        build = version.fingerprint(Path(__file__).resolve().parents[1])
        if (ready.path, ready.pid, ready.store_id, ready.socket, ready.build_id, ready.schema_digest) != (
                str(path), native.pid, idle.store, endpoint, build, schema) or before != members():
            raise StartupRefused('startup_ready')

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(_remaining(deadline))
            channel.connect(endpoint)
            if _require_child(channel, child) != native:
                raise StartupRefused('startup_peer')
            reply = api_client.ApiClient(channel, registry, schema)._discover(ready, deadline=deadline)
            if (reply['store_kind'], reply['store_id'], reply['build_id'], reply['schema_digest']) != (
                    'isolated', idle.store, build, schema):
                raise StartupRefused('startup_discovery')
            if _require_child(channel, child) != native or before != members():
                raise StartupRefused('startup_peer')
        instance = reply['runtime_instance_id']
        epoch = UUID(hex=instance)
        if epoch.hex != instance:
            raise StartupRefused('startup_discovery')
        return IsolatedWitness(_idle_tuple(idle), store_layout._IncumbentOwner(
            str(epoch), *native, str(folder), notifier))
    finally:
        os.close(fd)


def _retain_isolated_retirement(selection, frame, witness):
    try:
        idle, proof = store_layout._decode_idle_receipt(frame)
        evidence = json.loads(proof.evidence)
        if (proof.kind != 'retirement' or set(evidence) != {'arm', 'settlement_sha256', 'nonce'}
                or store_layout._canonical_frame(evidence) != proof.evidence
                or not _HEX_VALUE.fullmatch(evidence['settlement_sha256'])
                or not re.fullmatch(r'[0-9a-f]{32}', evidence['nonce'])):
            raise StartupRefused('retirement-unproved')
        arm = store_layout.IncumbentGuard._parse_record(store_layout._canonical_frame(evidence['arm']))
        if (arm.phase != 'armed' or proof.prior_epoch != witness.owner.epoch
                or arm.owner != witness.owner or _idle_tuple(arm) != witness.idle
                or _idle_tuple(idle) != witness.idle
                or (idle.root, idle.project) != (_selection_identity(selection.root, False), selection.project)):
            raise StartupRefused('retirement-unproved')
        with store_layout.IncumbentGuard.acquire(selection.root, expected_lock=idle.lock) as guard:
            guard.verify_idle(idle, proof)
            _retain_selected_receipt(selection.root, selection.project, frame,
                                     check_idle=lambda: guard._current(idle))
    except (OSError, ValueError, TypeError, KeyError, RecursionError, store_layout.LayoutFault) as error:
        raise StartupRefused('retirement-unproved') from error


def _isolated_failure(child, retirement, data, error, stop, observations):
    if child.poll() is None:
        _reap_failed_start(child, stop)
    limit = store_layout._IDLE_RECEIPT_LIMIT + 1
    while len(data) < limit and select.select([retirement], [], [], 0)[0]:
        part = os.read(retirement, limit - len(data))
        if not part:
            break
        data.extend(part)
    detail = dict(getattr(error, 'detail', None) or {})
    detail.update(observations, child_exit_status=child.returncode,
                  retirement_bytes=bytes(data[:limit]), inner_reason=getattr(error, 'reason', type(error).__name__))
    reason = 'retirement-unproved' if data else 'retirement-incomplete'
    return StartupRefused(reason, detail=detail)


def _run_isolated_child(selection, frame, idle, launch, show, stop):
    from relay_engine import api_client, api_service, errors

    with ExitStack() as pipes:
        idle_read, idle_write = os.pipe()
        idle_input = pipes.enter_context(os.fdopen(idle_read, 'rb', buffering=0))
        idle_output = pipes.enter_context(os.fdopen(idle_write, 'wb', buffering=0))
        retire_read, retire_write = os.pipe()
        retirement = pipes.enter_context(os.fdopen(retire_read, 'rb', buffering=0))
        retire_output = pipes.enter_context(os.fdopen(retire_write, 'wb', buffering=0))
        environment = dict(os.environ, ADT_PRIVATE_IDLE_FD=str(idle_read),
                           ADT_PRIVATE_RETIREMENT_FD=str(retire_write))
        environment.pop('ADT_PRIVATE_START_SOCKET', None)
        stop.require_running()
        with ExitStack() as ready_writer:
            ready_read, ready_write = os.pipe()
            ready_writer.callback(os.close, ready_write)
            pipes.callback(os.close, ready_read)
            command = ['engine', 'serve', '--store-root', str(selection.root),
                       '--seal-root', str(selection.seal_root)]
            if selection.bridge_port is not None:
                command += ['--bridge-port', str(selection.bridge_port)]
            child = launch(command, env=environment,
                           stdout=ready_write, pass_fds=(idle_read, retire_write), start_new_session=True)

        def reap_if_running():
            if child.poll() is None:
                _reap_failed_start(child, stop)

        pipes.callback(reap_if_running)
        idle_input.close()
        retire_output.close()
        data = bytearray()
        observations = {}
        deadline = time.monotonic() + _START_SECONDS
        try:
            native = NativeIdentity.read(child.pid)
            observations['native'] = native
            try:
                api_service._write_private_frame(os.dup(idle_write), frame, deadline)
            finally:
                idle_output.close()
            path = _isolated_ready_path(ready_read, child, stop, deadline)
            observations['ready_path'] = str(path)
            # adt_cli serves with the notifier configured whenever it is given a bridge port.
            notifier = 'off' if selection.bridge_port is None else 'configured'
            witness = _observe_isolated(child, native, idle, path, deadline, notifier)
            observations['witness'] = witness
            with closing(store_layout.open_catalogue_readonly(selection.root)) as conn:
                _require_selected_route(conn, idle.project)
            stop.require_running()
            show(str(path))
            returned = _read_retirement(child, retire_read, stop, data)
            _retain_isolated_retirement(selection, returned, witness)
        except (StartupRefused, OSError, ValueError, TypeError, KeyError, store_layout.LayoutFault,
                api_client.LocalRefusal, api_client.EndpointUnavailable, sqlite3.Error, errors.EngineError) as error:
            idle_output.close()
            raise _isolated_failure(child, retire_read, data, error, stop, observations) from error


def run_isolated(root, project, *, seal_root, initialize, project_name, launch, show, bridge_port=None):
    selection = isolated_selection(root, project, seal_root=seal_root, initialize=initialize,
                                   project_name=project_name, bridge_port=bridge_port)
    with _owner_stop() as stop:
        stop.require_running()
        if initialize:
            with _receipt_directory(selection.root):
                pass
            try:
                frame = _isolated_birth(selection, str(uuid4()))
            except _BirthStoreReverted:
                show(strings.render('engine-isolated-birth-store-reverted-remedy',
                                    project=selection.project, path=str(selection.root)))
                return 1
        else:
            frame, _ = _isolated_restart(selection)
        idle = _prepare_isolated_launch(selection, frame, retain=initialize)
        _run_isolated_child(selection, frame, idle, launch, show, stop)
        show('The Store stopped cleanly and its verified restart receipt was retained.')
        return 0
