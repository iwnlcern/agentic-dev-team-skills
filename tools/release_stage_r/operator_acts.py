"""Run only checked product acts with the operator on the native terminal."""

import os
import subprocess
import sys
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


class Session:
    """Use the product CLI's installed check. Never read or send a password."""

    def __init__(self, repo, *, terminal=None, run=None):
        self.repo = Path(repo)
        self.terminal = has_terminal if terminal is None else terminal
        self.run = subprocess.run if run is None else run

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
            code = self.run(command, cwd=self.repo, check=False, timeout=ACT_TIMEOUT).returncode
        except subprocess.TimeoutExpired:
            return StepRecord(label, command, 124, f"{label}: timed out after {ACT_TIMEOUT}s", expected)
        except OSError as error:
            return StepRecord(label, command, 1, f"{label}: could not start ({error.strerror})", expected)
        message = f"{label}: exit {code}"
        return StepRecord(label, command, code, message, expected)


def run_rows(session):
    """Keep unimplemented acts held. Task 7 supplies R10 at this boundary."""
    return [RowResult("R10", "held", (), ("R10 operator migration (Task 7)",))]
