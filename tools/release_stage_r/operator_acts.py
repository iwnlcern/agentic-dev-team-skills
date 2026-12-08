"""Run only checked product acts with the operator on the native terminal."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from .rows import RowResult, StepRecord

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


def _run_foreground(command, *, cwd, timeout):
    tty = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    original = os.getpgrp()
    try:
        if os.tcgetpgrp(tty) != original:
            raise OSError("operator command is not in the foreground")
        read_fd, write_fd = os.pipe()
        proc = None
        try:
            launcher = (sys.executable, "-c", _FOREGROUND_EXEC, str(read_fd), *command)
            proc = subprocess.Popen(launcher, cwd=cwd, process_group=0, pass_fds=(read_fd,))
            _foreground(tty, proc.pid)
            os.write(write_fd, b"1")
            try:
                status = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired as error:
                raise subprocess.TimeoutExpired(command, timeout) from error
            return subprocess.CompletedProcess(command, status)
        except BaseException:
            if proc is not None:
                _stop_group(proc)
            raise
        finally:
            try:
                if proc is not None:
                    _foreground(tty, original)
            finally:
                os.close(read_fd)
                os.close(write_fd)
    finally:
        os.close(tty)


class Session:
    """Use the product CLI's installed check. Never read or send a password."""

    def __init__(self, repo, *, terminal=None, run=None):
        self.repo = Path(repo)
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
        try:
            # Inherit the terminal. In particular, do not pipe answers to sudo
            # or capture the prompts that the operator must be able to see.
            code = self.run(command, cwd=self.repo, timeout=ACT_TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            return StepRecord(label, command, 124, f"{label}: timed out after {ACT_TIMEOUT}s", expected)
        except OSError as error:
            return StepRecord(label, command, 1, f"{label}: could not start ({error.strerror or str(error)})", expected)
        message = f"{label}: exit {code}"
        return StepRecord(label, command, code, message, expected)


def run_rows(session):
    """Keep unimplemented acts held. Task 7 supplies R10 at this boundary."""
    return [RowResult("R10", "held", (), ("R10 operator migration (Task 7)",))]
