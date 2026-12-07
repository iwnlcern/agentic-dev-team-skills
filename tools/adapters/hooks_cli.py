"""Public, checkout-scoped installation, removal and inspection of Git hooks."""

from collections.abc import Mapping
from importlib import import_module
import os
import shlex
import sys
import time

from relay_engine import api_client, lifecycle_paths, store_layout
from relay_engine.adt_cli import CommandGroup

from . import hook_files as hooks


CHECKOUT_LOCK_WAIT_S = 10.0
_ROUTE_WAIT_S = 10.0
_REGISTERED = "this checkout is registered, so its hooks stay; the operator unregisters it from their own terminal first"
_NO_ROUTE_ANSWER = ("the engine is not running, so I cannot tell whether this checkout is registered; "
                    "start it, then run this again")
_MOVED = "the checkout moved while the command ran; run it again"
_ROUTE_FAILURES = (api_client.EndpointUnavailable, api_client.LocalRefusal, OSError)
_STATUS_WORDS = {"not-executable": "not executable", "old-version": "old version", "not-a-file": "not a file"}


def _refuse(reason):
    print(f"refused: {reason}", file=sys.stderr)
    return 1


def _load_lock():
    return import_module("relay_engine.checkout_lock")


def _read_route(git_common_dir):
    target = lifecycle_paths.console_target(str(store_layout.production_root()), keep_client=True)
    if isinstance(target, lifecycle_paths.ConsoleTargetUnavailable):
        raise api_client.EndpointUnavailable("not_performed")
    client = target.client
    try:
        return client.call("checkout.route", {"git_common_dir": git_common_dir},
                           deadline=time.monotonic() + _ROUTE_WAIT_S)
    finally:
        client.close()


def _flag(read_route, path, field):
    try:
        answer = read_route(path)
    except _ROUTE_FAILURES:
        return None
    if not isinstance(answer, Mapping):
        return None
    value = answer.get(field)
    return value if type(value) is str and value in ("true", "false") else None


def _hooks_problem(result, common):
    folder = os.path.join(common, "hooks")
    if isinstance(result, hooks.HooksDirElsewhere):
        if result.scope in ("global", "system"):
            where = f"your {result.scope} Git settings"
            fix = (f"Set `core.hooksPath` in this checkout to {folder}; your other repositories keep theirs. "
                   "Then run this again.")
        else:
            where = result.scope
            fix = f"Move these hooks into {folder} and remove the setting, then run this again."
        return (f"This checkout's Git runs hooks from {result.value}, set in {where}. "
                "The kit only installs its hooks into the checkout's own hooks folder. Nothing changed.",
                fix)
    if isinstance(result, hooks.HooksNotAFolder):
        what = f"a link to {result.target}" if result.what == "link" else "a file"
        return (f"The checkout's hooks folder {folder} is {what}, not a folder. Nothing changed.",
                "Replace it with a folder, then run this again.")
    if isinstance(result, hooks.LocalHookConflict):
        first, second = result.files
        return (f"{first} and {second} both hold hooks of this project. Nothing changed.",
                f"Keep the one you want at {result.name} and delete the other, then run this again.")
    if isinstance(result, hooks.HooksUnreadable):
        return f"Git could not read this checkout's hook settings: {result.message}. Nothing changed.", None
    if isinstance(result, hooks.GitTooOld):
        return f"This needs Git 2.26 or later; found {result.version}. Nothing changed.", None
    raise TypeError(f"unhandled hook result: {type(result).__name__}")


def _print_problem(result, common):
    message, remedy = _hooks_problem(result, common)
    print(message, file=sys.stderr)
    if remedy:
        print(remedy, file=sys.stderr)
    return 1


def _status(resolved, read_route):
    common = resolved.git_common_dir
    fd = os.open(common, os.O_RDONLY | os.O_DIRECTORY)
    try:
        result = hooks.inspect_hooks(fd)
    finally:
        os.close(fd)
    registration = {"true": "registered", "false": "not registered"}.get(
        _flag(read_route, common, "registered"), "registration unknown")
    path = resolved.worktree_path
    checkout = shlex.quote(path)
    width = max(len(path), len("checkout"))
    print(f"{'checkout':<{width}}  {'reference-transaction':<21}  {'pre-push':<14}  registration")
    if not isinstance(result, hooks.HooksState):
        message, remedy = _hooks_problem(result, common)
        print(f"{path}  {registration}, hooks not working: {message}")
        if remedy:
            print(f"  remedy: {remedy}")
        if isinstance(result, hooks.HooksNotAFolder):
            print(f"  then run `adt hooks install --checkout {checkout}`")
        return 0

    states = {name: "missing" for name in result.missing}
    states.update((name, _STATUS_WORDS[tag]) for name, tag in result.not_current)
    reference, pre_push = (states.get(name, "ok") for name in hooks.HOOK_NAMES)
    if registration == "not registered" and len(result.missing) == len(hooks.HOOK_NAMES):
        print(f"{path}  not registered: no hooks")
    else:
        print(f"{path}  {reference:<21}  {pre_push:<14}  {registration}")
        if states:
            print(f"  remedy: run `adt hooks install --checkout {checkout}` to repair the kit hooks")
    return 0


def _install(resolved, held):
    result = hooks.install_hooks(held.fd)
    if not isinstance(result, hooks.Installed):
        return _print_problem(result, resolved.git_common_dir)
    for name in result.written:
        action = "installed, your own hook is chained" if name in result.chained else "installed"
        print(f"{name}: {action}")
    return 0


def _still_at(path, expected):
    try:
        found = os.stat(path)
    except OSError:
        return False
    return (found.st_dev, found.st_ino) == expected


def _render_removal(result, common):
    if isinstance(result, hooks.HooksNotAFolder):
        return _print_problem(result, common)
    for name, action in result.done:
        detail = "deleted" if action == "deleted" else "your own hook restored"
        print(f"removed: {name} ({detail})")
    if isinstance(result, hooks.Removed):
        return 0
    for name, state in result.remaining:
        if state == "stub":
            detail = "the kit's hook is still there and still checks; run this again once the error below is fixed"
        elif state == "absent":
            detail = (f"the kit's hook is gone and your own hook, saved as {name}.adt-local, is not back yet; "
                      "run this again once the error below is fixed")
        else:
            detail = (f"{name} and {name}.adt-local are both hooks that are not the kit's, so the kit changes "
                      f"neither; keep the one you want as {name}, delete the other, then run this again")
        print(f"not finished: {name}: {detail}", file=sys.stderr)
    error = result.error
    if error.files:
        cause = " and ".join(error.files)
    elif error.errno is not None:
        cause = os.strerror(error.errno)
    else:
        cause = "no error number available"
    print(f"error: {error.call} on {error.name}: {cause}", file=sys.stderr)
    return 1


def _remove(resolved, held, read_route):
    common = resolved.git_common_dir
    # Presence is enough to refuse. Do not follow a link or trust a file's contents.
    try:
        os.stat("adt-checkout-id", dir_fd=held.fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    except OSError:
        return _refuse("I cannot check this checkout's registration file; its hooks stay")
    else:
        return _refuse(_REGISTERED)

    identity = os.fstat(held.fd)
    expected = (identity.st_dev, identity.st_ino)
    if not _still_at(common, expected):
        return _refuse(_MOVED)
    is_open = _flag(read_route, common, "open_on_inode")
    if not _still_at(common, expected):
        return _refuse(_MOVED)
    if is_open == "true":
        return _refuse(_REGISTERED)
    if is_open != "false":
        return _refuse(_NO_ROUTE_ANSWER)
    return _render_removal(hooks.remove_hooks(held.fd), common)


def run(args, *, load_lock, read_route):
    try:
        path = os.path.abspath(args.checkout if args.checkout is not None else os.getcwd())
        resolved = hooks.resolve_checkout_path(path)
        if isinstance(resolved, hooks.ResolveFailure):
            if resolved.kind == "not_a_checkout":
                return _refuse(f"{path} is not a Git checkout with a working tree")
            detail = f": {resolved.git_message}" if resolved.git_message else ""
            return _refuse(f"Git did not resolve checkout {path}{detail}")
        if args.hooks_action == "status":
            return _status(resolved, read_route)
        try:
            lock = load_lock()
        except ImportError:
            return _refuse("the checkout lock is unavailable; no hooks changed")
        try:
            with lock.hold(resolved.git_common_dir, timeout_ns=int(CHECKOUT_LOCK_WAIT_S * 1_000_000_000)) as held:
                if args.hooks_action == "install":
                    return _install(resolved, held)
                return _remove(resolved, held, read_route)
        except lock.CheckoutBusy:
            return _refuse("another kit command is working on this checkout; run this again when it has finished")
    except OSError as error:
        return _refuse(f"could not access the checkout: {error}")


def _command(args):
    return run(args, load_lock=_load_lock, read_route=_read_route)


def _build(commands):
    group = commands.add_parser("hooks", help="install, remove or inspect this checkout's Git hooks")
    actions = group.add_subparsers(dest="hooks_action", required=True)
    for name in ("install", "remove"):
        command = actions.add_parser(name)
        command.add_argument("--checkout", required=True, metavar="PATH")
        command.set_defaults(handler=_command)
    status = actions.add_parser(
        "status", description="Inspect the current checkout unless --checkout is given. "
        "Print registration unknown if the engine does not give a registration answer.")
    status.add_argument("--checkout", metavar="PATH")
    status.set_defaults(handler=_command)


HOOKS_GROUP = CommandGroup("hooks", _build)
