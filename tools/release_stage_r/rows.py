"""Stage R row registry, held reporting and result records."""

from dataclasses import dataclass
import sys
from typing import Callable, Literal


@dataclass(frozen=True)
class StepRecord:
    step: str
    command: tuple[str, ...]
    exit: int
    observed: object
    expected: object


@dataclass(frozen=True)
class RowResult:
    row: str
    outcome: Literal["pass", "fail", "held"]
    steps: tuple[StepRecord, ...]
    held: tuple[str, ...]


@dataclass(frozen=True)
class Row:
    name: str
    gates: tuple[str, ...]
    run: Callable[[], RowResult] | None


FRANK_HANDOFF = "Frank runner path and flags"
HARNESS_HANDOFF = "Harness copied workspace, r17 seam manifest and named mismatch witness"
R10_NATIVE = "R10 macOS operator-acts result"
R10_IMAGE_GRANT = "R10 Linux operator-acts image (root's image grant)"
R6_DEFERRAL_AUTHORITY = "v3-run/SITREP-orchestrator-planner-20261113-230349.md item 1b"
R14_GATES = (
    "G12 isolated start (Packet A and first-project gate)",
    "adt seat claim",
    "adt seat issue",
    "Adapter ringing doorbell (Task 7)",
    "adt connect --list (Adapter Task 8)",
    "Kit shipped setup and delivery text (Units 3 and 4)",
    "Platform step 2 of Authority r22 section 1.10 with Kit's template edits",
)

# Product probes and row callbacks land with their separately granted tasks.
# Until then the row implementation itself is a missing prerequisite.
# R2 removes the old pdc step with R1. R13 is the aggregate, not its own row.
ROWS = (
    Row("R1", ("R1 consumer listing (Task 3)",), None),
    Row("R3", ("R3 migration comparison (Task 8)",), None),
    Row("R4", (HARNESS_HANDOFF, "R4 harness manifest refusal (Task 8)"), None),
    Row("R5", (FRANK_HANDOFF, "R5 isolated Frank check (Task 10)"), None),
    Row("R7", ("R7 isolated corpus-root lint (Task 2)",), None),
    Row("R8", ("R8 start paths (Task 4)",), None),
    Row("R9", ("R9 restore with cancellation (Task 6)",), None),
    Row("R10", (R10_NATIVE,), None),
    Row("R11", ("R11 batched delivery waits (Task 9)",), None),
    Row("R12", ("R12 Authority A-5 benchmark (Task 9)",), None),
    Row("R14", R14_GATES, None),
)


def select(names):
    by_name = {row.name: row for row in ROWS}
    if names == "all":
        return ROWS
    selected = tuple(dict.fromkeys(name.strip() for name in names.split(",")))
    for name in selected:
        if name not in by_name:
            raise ValueError(f"unknown row {name!r}")
    return tuple(by_name[name] for name in selected)


def run_rows(selected, present=(), *, include_linux=False):
    results = []
    for row in selected:
        gates = row.gates
        if row.name == "R10":
            if sys.platform != "darwin":
                gates = (R10_IMAGE_GRANT,)
            elif include_linux:
                gates = (*gates, R10_IMAGE_GRANT)
        missing = tuple(gate for gate in gates if gate not in present)
        if missing:
            results.append(RowResult(row.name, "held", (), missing))
        elif row.run is None:
            results.append(RowResult(row.name, "held", (), (f"{row.name} row implementation",)))
        else:
            results.append(row.run())
    return results


def exit_status(results, *, full_failed=False):
    if full_failed or any(result.outcome == "fail" for result in results):
        return 1
    return 3 if any(result.outcome == "held" for result in results) else 0
