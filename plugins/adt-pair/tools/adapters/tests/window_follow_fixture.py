"""Test-only launcher for monitor cases whose selected window is a fixture."""

import os
from pathlib import Path
import runpy
import sys


def fixed_window(window, pid, start=None):
    current_start = window.process_start(pid)
    start = current_start if start is None else start
    if os.path.isdir("/proc/self") and "start_id" in window.Window.__dataclass_fields__:
        stable = window.process_start_id(pid)
        _, boot, ticks = stable.split(":")
        observed_ticks = int(ticks)
        if start != current_start:
            # The reuse case presents a sampled identity different from the live process.
            observed_ticks += 10000
        stable = f"linux:{boot}:{observed_ticks}"
        return window.Window(
            "claude-code", f"cc-{pid}-l{observed_ticks}-{boot}", pid,
            start, None, "structural", start_id=stable,
        )
    return window.Window(
        "claude-code", f"cc-{pid}-{window.lstart_epoch(start)}", pid,
        start, None, "structural",
    )


def run(path, pid, start, argv):
    path = str(Path(path).resolve())
    sys.path.insert(0, str(Path(path).parent))
    sys.argv = [path, *argv]

    def inject_at_main(frame, event, _arg):
        # Enter through the real __main__ module so its early signal handlers
        # and import-delay markers retain their original execution order.
        if event == "call" and frame.f_code.co_filename == path and frame.f_code.co_name == "main":
            sys.settrace(None)
            monitor = frame.f_globals
            fixture = fixed_window(monitor["window"], pid, start or None)
            monitor["follow_window"] = lambda *_args, **_kwargs: fixture
        return None

    sys.settrace(inject_at_main)
    try:
        runpy.run_path(path, run_name="__main__")
    finally:
        sys.settrace(None)


if __name__ == "__main__":
    run(sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4:])
