"""Run only checked product acts with the operator on the native terminal."""

import os
import selectors
import signal
import subprocess
import sys
import time
from pathlib import Path

from .rows import StepRecord
from .write_scope import permit_r10_child

ACT_TIMEOUT = 180
_CHECKED = (
    ("store", "migrate", "start"),
    ("store", "migrate", "continue"),
    ("store", "migrate", "undo"),
    ("store", "unmark"),
)


def has_terminal():
    if not sys.stdin.isatty():
        return False
    try:
        fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return False
    os.close(fd)
    return True


# The child must not read from the terminal before it is foreground.
# This latch sends one byte, not terminal input or an operator answer.
_FOREGROUND_EXEC = """
import os, sys
fd = int(sys.argv[1])
go = os.read(fd, 1)
os.close(fd)
if go != b"1":
    sys.exit(125)
os.execv(sys.argv[2], sys.argv[2:])
"""


def _foreground(tty, group):
    # tcsetpgrp must also work when reclaiming the terminal from a child.
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
    try:
        os.tcsetpgrp(tty, group)
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _signal_group(group, sig):
    try:
        os.killpg(group, sig)
    except (ProcessLookupError, PermissionError):
        # A privileged descendant can remain after our direct child exits.
        # A denied signal must not replace the act's timeout result.
        return False
    return True


def _stop_group(proc):
    try:
        if _signal_group(proc.pid, signal.SIGTERM):
            # Give the CLI and sudo monitor a short chance to close their own
            # children. Escalate even if the CLI already exited.
            time.sleep(0.2)
            _signal_group(proc.pid, signal.SIGKILL)
    finally:
        proc.wait()


def _observe_line(proc, expected, timeout):
    # Observe stdout only. The child still reads directly from the terminal.
    deadline = time.monotonic() + timeout
    matched = False
    pending = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(proc.stdout, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                raise subprocess.TimeoutExpired(proc.args, timeout)
            data = os.read(proc.stdout.fileno(), 4096)
            if not data:
                break
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
            for byte in data:
                if byte == 10:
                    matched |= pending == expected
                    pending.clear()
                elif len(pending) <= len(expected):
                    pending.append(byte)
        remaining = max(0, deadline - time.monotonic())
        return proc.wait(timeout=remaining), expected if matched else None


def _run_foreground(command, *, cwd, timeout, observe_line=None, env=None):
    tty = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    original = os.getpgrp()
    try:
        if os.tcgetpgrp(tty) != original:
            raise OSError("operator command is not in the foreground")
        read_fd, write_fd = os.pipe()
        proc = None
        try:
            launcher = (sys.executable, "-c", _FOREGROUND_EXEC, str(read_fd), *command)
            with permit_r10_child('operator', launcher, cwd):
                proc = subprocess.Popen(launcher, cwd=cwd, process_group=0, pass_fds=(read_fd,),
                                        stdout=subprocess.PIPE if observe_line is not None else None, env=env)
            _foreground(tty, proc.pid)
            os.write(write_fd, b"1")
            try:
                if observe_line is None:
                    status, line = proc.wait(timeout=timeout), None
                else:
                    status, line = _observe_line(proc, observe_line, timeout)
            except subprocess.TimeoutExpired as error:
                raise subprocess.TimeoutExpired(command, timeout) from error
            return subprocess.CompletedProcess(command, status, stdout=line)
        except BaseException:
            if proc is not None:
                _stop_group(proc)
            raise
        finally:
            try:
                if proc is not None:
                    _foreground(tty, original)
            finally:
                if proc is not None and proc.stdout is not None:
                    proc.stdout.close()
                os.close(read_fd)
                os.close(write_fd)
    finally:
        os.close(tty)


class Session:
    """Use the product CLI's installed check. Never read or send a password."""

    def __init__(self, repo, *, terminal=None, run=None, scratch=None):
        self.repo = Path(repo)
        self.scratch = scratch
        self.terminal = has_terminal if terminal is None else terminal
        self.run = _run_foreground if run is None else run

    def act(self, *args):
        command = (sys.executable, str(self.repo / "tools/adt"), *args)
        label = "adt " + " ".join(args)
        expected = "installed operator check accepts and the command exits 0"
        if not any(args[:len(prefix)] == prefix for prefix in _CHECKED):
            return StepRecord(label, command, 2, f"{label}: not a checked Stage R act", expected)
        if not self.terminal():
            return StepRecord(label, command, 2, f"{label}: operator terminal required", expected)
        wanted = None
        options = {}
        if self.scratch is not None:
            from .migration import _fixtures_env

            from .write_scope import step_scratch

            scratch = step_scratch(self.scratch)
            options['env'] = _fixtures_env(scratch)
        else:
            scratch = self.repo
        if args[:2] == ('store', 'unmark') and len(args) >= 3:
            from relay_engine import strings

            wanted = strings.render('store-unmark-no-offer', job=args[2]).encode('utf-8')
            options['observe_line'] = wanted
        try:
            # Inherit stdin and stderr. Only unmark observes one stdout line,
            # and the observer displays its output immediately on the terminal.
            result = self.run(command, cwd=scratch, timeout=ACT_TIMEOUT, **options)
            code = result.returncode
        except subprocess.TimeoutExpired:
            return StepRecord(label, command, 124, f"{label}: timed out after {ACT_TIMEOUT}s", expected)
        except OSError as error:
            return StepRecord(label, command, 1, f"{label}: could not start ({error.strerror or str(error)})", expected)
        message = f"{label}: exit {code}"
        if wanted is not None and result.stdout == wanted:
            message = {'diagnostic': 'store-unmark-no-offer', 'job': args[2]}
        return StepRecord(label, command, code, message, expected)


def run_rows(session, out, head, *, archive_root, copy=None, manifest=None, pin=None):
    from .migration import MigrationRun, run_r10

    if copy is not None and archive_root is None:
        raise ValueError('supply an explicit archive root')
    run = MigrationRun(session, out, head)
    real_root = None if copy is None else lambda: run.real_root(copy, manifest, pin, archive_root=archive_root)
    return [run_r10(fixture=run.fixtures, real_root=real_root)]
