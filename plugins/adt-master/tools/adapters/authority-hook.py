#!/usr/bin/env python3
"""Cold entry point for the host authority hook."""

import sys


def main(argv):
    if not argv or argv[0] != "pre-tool-use":
        return 0
    if sys.version_info < (3, 11):
        version = "{}.{}".format(*sys.version_info[:2])
        sys.stderr.write(
            "refused: python3 on PATH is {}; the kit's hooks need 3.11 or newer (adt.python-too-old)\n"
            "next: put Python 3.11 or newer first on PATH and start the session again; ask the operator if you cannot\n"
            .format(version)
        )
        return 2

    try:
        import time
        started = time.monotonic()
        import os
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
        from adapters.pre_tool_use import run_entry
        return run_entry(argv[1:], started=started)
    except Exception:
        # Keep this last-resort answer independent of kit imports.
        sys.stderr.write(
            "refused: the check failed inside the engine (fault)\n"
            "next: run adt engine status and tell the operator the fault it shows; "
            "ask operator if you cannot\n"
        )
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
