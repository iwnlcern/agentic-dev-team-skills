#!/usr/bin/env python3
"""Run the repository-only isolated Store parent on an explicit candidate."""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile


_SELECTORS = {'ADT_READY_FILE', 'ADT_KEY_FILE', 'ADT_SESSION_ID', 'PYTHONPATH', 'PYTHONHOME'}
_PRIVATE_FDS = ('ADT_PRIVATE_IDLE_FD', 'ADT_PRIVATE_RETIREMENT_FD')
# Any store id gives the same socket path length: the runtime key is always 16 hex digits.
_PLACEHOLDER_STORE = '00000000-0000-4000-8000-000000000000'


def _runtime_environment(runtime, platform=sys.platform):
    """The child's runtime base, inside the workspace: XDG_RUNTIME_DIR on Linux, HOME on macOS."""
    return {'XDG_RUNTIME_DIR': str(runtime)} if platform == 'linux' else {'HOME': str(runtime)}


def _child_environment(environment, private, *, scratch, runtime, platform=sys.platform):
    child = _scrub(environment)
    # The child's -B does not reach the notifier custodian it starts; this setting does (task note r3 3b).
    child.update(private, TMPDIR=scratch, PYTHONDONTWRITEBYTECODE='1', **_runtime_environment(runtime, platform))
    return child


def _check_runtime_base(runtime, workspace, environment, platform=sys.platform):
    """Refuse unless the child's socket path, read from its own environment, is under runtime and in the bound."""
    from relay_engine import lifecycle_paths

    child = _child_environment(environment, {}, scratch=str(workspace), runtime=runtime, platform=platform)
    try:
        # The child engine resolves an unset HOME through os.path.expanduser, so the check does too.
        socket = lifecycle_paths.socket_path(_PLACEHOLDER_STORE, platform=platform, environ=child,
                                             home=child.get('HOME') or os.path.expanduser('~'))
    except ValueError as error:
        if str(error) != 'socket_path_unsupported':
            raise
        raise ValueError(f'the engine socket path under the workspace {workspace} would be too long; '
                         'use a shorter workspace path') from None
    if not Path(socket).is_relative_to(runtime):
        raise ValueError(f'the runtime folder {runtime} cannot be the engine\'s runtime base; '
                         'it must be a folder of your own with mode 0700')


def _scrub(environment):
    return {name: value for name, value in environment.items()
            if name not in _SELECTORS and not name.startswith(('GIT_', 'ADT_PRIVATE_'))}


def _private_directory(directory):
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError('workspace and receipt folders must be owned mode-0700 directories')


def _arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('candidate', 'interpreter', 'workspace', 'root'):
        parser.add_argument(f'--{name}', required=True, type=Path)
    parser.add_argument('--seal-root', required=True, metavar='PATH')
    parser.add_argument('--head', required=True)
    parser.add_argument('--project', required=True)
    parser.add_argument('--initialize', action='store_true')
    parser.add_argument('--project-name')
    # Checked in main, so a bad value refuses with the runner's one JSON line before any start.
    parser.add_argument('--bridge-port')
    return parser.parse_args(argv)


def _bridge_port(value):
    if value is None:
        return None
    if re.fullmatch(r'[0-9]{1,5}', value) is None or int(value) > 65535:
        raise ValueError('--bridge-port must be an integer from 0 to 65535')
    return int(value)


def main(argv=None):
    from relay_engine import owner_start, store_layout

    args = _arguments(argv)
    candidate, python, workspace, root = args.candidate, args.interpreter, args.workspace, args.root
    try:
        bridge_port = _bridge_port(args.bridge_port)
        if (not candidate.is_absolute() or candidate != candidate.resolve()
                or candidate != Path(__file__).resolve().parents[1]):
            raise ValueError('run the script in the absolute candidate checkout')
        if not python.is_absolute() or python.resolve() != Path(sys.executable).resolve():
            raise ValueError('invoke the runner with the supplied absolute interpreter')
        if not workspace.is_absolute() or workspace != workspace.resolve():
            raise ValueError('workspace must be absolute and canonical')
        _private_directory(workspace)
        if not root.is_absolute() or root.parent != workspace:
            raise ValueError('root must be a direct child of the owned workspace')
        owner_start.isolated_selection(root, args.project, seal_root=args.seal_root,
                                       initialize=args.initialize,
                                       project_name=args.project_name, bridge_port=bridge_port)
        if re.fullmatch(r'[0-9a-f]{40}', args.head) is None:
            raise ValueError('head must be the full granted commit')
        environment = _scrub(os.environ)
        head = subprocess.check_output(['git', '-C', str(candidate), 'rev-parse', '--verify', 'HEAD'],
                                       env=environment, text=True, timeout=10).strip()
        if head != args.head:
            raise ValueError('candidate differs from the granted head')
        if subprocess.check_output(['git', '-C', str(candidate), 'status', '--porcelain',
                                    '--untracked-files=all'], env=environment, timeout=10):
            raise ValueError('candidate working tree is not clean')

        runtime = workspace / '.adt-runtime'
        runtime.mkdir(mode=0o700, exist_ok=True)
        _private_directory(runtime)
        _check_runtime_base(runtime, workspace, environment)
        owner = workspace / '.adt-owner'
        receipts = owner / 'receipts'
        for folder in (owner, receipts):
            folder.mkdir(mode=0o700, exist_ok=True)
            _private_directory(folder)
        scratch = tempfile.mkdtemp(prefix='scratch-', dir=workspace)
        print(json.dumps({'candidate': str(candidate), 'head': head, 'interpreter': str(python),
                          'workspace': str(workspace), 'root': str(root), 'tmpdir': scratch,
                          'runtime_base': str(runtime),
                          'project': args.project, 'initialize': args.initialize,
                          'bridge_port': bridge_port,
                          'project_name': args.project_name, 'host': tuple(os.uname()),
                          'python_version': sys.version.split()[0],
                          'scrub_names': sorted(_SELECTORS),
                          'scrub_prefixes': ['GIT_', 'ADT_PRIVATE_']}, sort_keys=True),
              file=sys.stderr, flush=True)

        def launch(command, *, env, pass_fds, stdout, start_new_session):
            private = {name: env[name] for name in _PRIVATE_FDS}
            if tuple(int(private[name]) for name in _PRIVATE_FDS) != pass_fds:
                raise ValueError('unexpected private launch descriptors')
            child_env = _child_environment(env, private, scratch=scratch, runtime=runtime)
            child_argv = [str(python), '-s', '-E', '-B', str(candidate / 'tools' / 'adt'), *command]
            print(json.dumps({'launch_argv': child_argv, 'private_descriptors': list(_PRIVATE_FDS)},
                             sort_keys=True), file=sys.stderr, flush=True)
            return subprocess.Popen(child_argv, cwd=candidate, env=child_env, pass_fds=pass_fds, stdout=stdout,
                                    stdin=subprocess.DEVNULL, start_new_session=start_new_session)

        return owner_start.run_isolated(root, args.project, seal_root=args.seal_root,
                                       initialize=args.initialize,
                                       project_name=args.project_name, launch=launch,
                                       show=lambda line: print(line, flush=True), bridge_port=bridge_port)
    except (ValueError, OSError, store_layout.LayoutFault, subprocess.SubprocessError) as error:
        detail = getattr(error, 'detail', None) or {}
        status = {'reason': getattr(error, 'reason', getattr(error, 'cause', str(error)))}
        for key in ('child_exit_status', 'inner_reason', 'branch', 'ready_path'):
            if key in detail:
                status[key] = detail[key]
        print(json.dumps(status, sort_keys=True), file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
