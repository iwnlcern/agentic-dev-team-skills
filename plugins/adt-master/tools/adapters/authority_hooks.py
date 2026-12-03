"""Authority decisions for the Git hooks. All subprocesses share one budget."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Literal

from relay_engine import errors, guardrail, slips, strings
from relay_engine.adt_cli import CommandGroup

from . import seat_record


GIT_DEADLINE_S = 12.0
WAITING_S = 2.0
ACT_S = 10.0
PROBE_S = 1.0
REAP_RESERVE_S = 0.5
_REFUSAL = 10  # The installed stub translates a printed refusal to Git's 1.
_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID")
_HOST_IDS = (("claude-code", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_SESSION_ID"))
_OBJECT_ID = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")
_PROBE_OPEN = frozenset(("no-service", "connect-refused", "deadline", "fault"))


@dataclass(frozen=True)
class Decision:
    step: int
    action: Literal["pass", "refuse", "lookup", "act"]
    code: str | None = None


def decide(who: str, row: guardrail.Match | None, no_seat: str | None,
           transient_bypass: bool) -> Decision:
    if who == "unmarked":
        return Decision(1, "pass")
    if who == "unanswerable":
        return Decision(2, "refuse", "unanswerable")
    if row is None:
        return Decision(7, "pass")
    effect = "hook-bypass" if transient_bypass else row.effect
    data = guardrail.table()["effects"].get(effect, {})
    codes = data.get("hook_codes", ())
    code = codes[0] if codes else "unanswerable"
    if effect == "hook-disable":
        return Decision(3, "refuse", code)
    if effect == "commit":
        return Decision(4 if who == "none" else 5, "act")
    if no_seat == "pass":
        if effect == "pr-merge":
            return Decision(3 if who == "none" else 5, "act")
        return Decision(3, "lookup" if who == "none" else "refuse", code)
    return Decision(6, "refuse", code)


@dataclass(frozen=True)
class Deadline:
    end: float

    def within(self, started: float, limit: float) -> "Deadline":
        return Deadline(min(self.end, started + limit + REAP_RESERVE_S))

    def share(self, limit: float) -> float:
        return max(0.0, min(limit, self.end - time.monotonic() - REAP_RESERVE_S))


@dataclass(frozen=True)
class Child:
    status: int | None
    stdout: bytes = b""
    problem: str | None = None


def _run(argv: list[str], deadline: Deadline, limit: float, *, waiting: bool = False) -> Child:
    budget = deadline.share(limit)
    if budget <= 0:
        return Child(None, problem="deadline")
    end = time.monotonic() + budget
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        child = subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except (OSError, ValueError):
        return Child(None, problem="fault")
    try:
        if waiting and end - time.monotonic() > WAITING_S:
            try:
                out, _ = child.communicate(timeout=WAITING_S)
                return Child(child.returncode, out)
            except subprocess.TimeoutExpired:
                print("waiting for the engine to answer (up to 10 s)…", file=sys.stderr, flush=True)
        out, _ = child.communicate(timeout=max(0.0, end - time.monotonic()))
        return Child(child.returncode, out)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        # Do not drain a pipe after the deadline. The reserve is for reaping.
        child.wait(timeout=max(0.0, deadline.end - time.monotonic()))
        return Child(None, problem="deadline")
    finally:
        if child.stdout is not None:
            child.stdout.close()


@dataclass(frozen=True)
class Reply:
    status: int | None
    row: dict
    problem: str | None = None

    @property
    def code(self):
        return self.row.get("code")

    @property
    def outcome(self):
        return self.row.get("outcome")


def run_act(home: Path, deadline: Deadline, effect: str, ref: str, host: str, session: str,
            *, seat: str | None = None, head: str | None = None) -> Reply:
    limit = PROBE_S if seat is None else ACT_S
    share = deadline.share(limit)
    if share < 0.001:
        return Reply(None, {}, "deadline")
    argv = [str(home / ".adt/bin/adt"), "act", "--effect", effect,
            "--checkout", os.getcwd(), "--ref", ref, "--host", host, "--host-session", session]
    if head is not None:
        argv.extend(("--head", head))
    argv.extend(("--no-record",) if seat is None else ("--seat", seat))
    argv.extend(("--deadline-ms", str(min(int(limit * 1000), int(share * 1000)))))
    child = _run(argv, deadline, share, waiting=seat is not None)
    try:
        row = json.loads(child.stdout)
    except (ValueError, UnicodeError, RecursionError):
        row = None
    if not isinstance(row, dict):
        return Reply(child.status, {}, child.problem or "fault")
    return Reply(child.status, row, child.problem)


def _unavailable(code: str) -> int:
    if code not in slips.UNAVAILABLE_CODES:
        code = "fault"
    reason, remedy = slips.unavailable_words(code)
    return _refusal(code, reason, remedy, "operator")


def _refusal(code: str, reason: str, remedy: str, unblocker: str) -> int:
    print(f"refused: {reason} ({code})", file=sys.stderr)
    print(f"next: {remedy}; ask {unblocker} if you cannot", file=sys.stderr)
    return _REFUSAL


def _protected_push(seat: str) -> int:
    reason = strings.render("error-authority-protected-ref-push-cause")
    remedy = strings.render("error-authority-protected-ref-push-remedy")
    return _refusal("authority.protected-ref-push", f"{reason} ({seat})", remedy, "operator")


def _engine_refusal(reply: Reply) -> int:
    if reply.outcome == "unavailable" and isinstance(reply.code, str):
        return _unavailable(reply.code)
    fields = [reply.row.get(key) for key in ("code", "reason", "remedy", "unblocker")]
    if all(isinstance(word, str) and word and word.splitlines() == [word] for word in fields):
        return _refusal(*fields)
    return _unavailable(reply.problem or "fault")


def _probe_clear(reply: Reply) -> bool:
    return (reply.status == 3 and reply.outcome == "no-seat"
            or reply.status == 4 and isinstance(reply.code, str) and reply.code in _PROBE_OPEN
            or not reply.row and reply.status not in (5, 6))


def _reachable(head: str, deadline: Deadline) -> bool:
    result = _run(["git", "rev-list", "--max-count=1", head, "--not", "--all"], deadline, PROBE_S)
    return result.status == 0 and result.stdout == b""


def _commit_rows(data: str, deadline: Deadline):
    for line in data.splitlines():
        fields = line.split()
        if len(fields) != 3:
            continue
        _, head, ref = fields
        if not _OBJECT_ID.fullmatch(head) or set(head) == {"0"}:
            continue
        # Keep part of the shortest possible engine share for the probe, even
        # when Git hangs. A failed query still passes the row to Authority.
        started = time.monotonic()
        query = deadline.within(started, PROBE_S / 2)
        if ref == "HEAD":
            symbolic = _run(["git", "symbolic-ref", "-q", "HEAD"], query, PROBE_S)
            if symbolic.status == 0:
                continue
        elif not ref.startswith("refs/heads/"):
            continue
        if not _reachable(head, query):
            yield guardrail.Match("commit", ref=ref, head=head), started


def _push_rows(data: str, table: dict):
    for update in guardrail.parse_prepush(data):
        if guardrail.protected(update.remote_ref, table["protected_refs"]):
            yield guardrail.Match("protected-push", ref=update.remote_ref)


def _judge(row: guardrail.Match, table: dict, home: Path, ids: list[tuple[str, str]],
           deadline: Deadline, started: float | None) -> int:
    if not ids:
        return _unavailable("unanswerable")
    try:
        records = [seat_record.read(host, session, home=home) for host, session in ids]
    except (seat_record.SeatRecordUnreadable, OSError, ValueError):
        return _unavailable("unanswerable")
    if len(ids) == 2:
        replies = [
            run_act(home, deadline.within(started, PROBE_S) if index == 0 and started is not None
                    else deadline, "lookup", row.ref, host, session)
            for index, (host, session) in enumerate(ids)
        ]
        if all(_probe_clear(reply) and (record is None or reply.status == 3)
               for reply, record in zip(replies, records)):
            return 0
        return _unavailable("unanswerable")
    (host, session), = ids
    record, = records
    no_seat = table["effects"].get(row.effect, {}).get("no_seat")
    decision = decide("seat" if record else "none", row, no_seat, False)
    if decision.action == "refuse":
        if decision.code == "authority.protected-ref-push" and record is not None:
            return _protected_push(record.seat_address)
        return _unavailable(decision.code or "unanswerable")
    if decision.action == "pass":
        return 0
    if decision.action == "lookup":
        reply = run_act(home, deadline, "lookup", row.ref, host, session)
        if _probe_clear(reply):
            return 0
        if reply.status == 6 and reply.outcome == "seat":
            seat = reply.row.get("seat_address") or reply.row.get("seat") or reply.row.get("seat_id")
            if isinstance(seat, str) and seat and seat.splitlines() == [seat]:
                return _protected_push(seat)
        return _engine_refusal(reply)
    assert started is not None  # Only reference-transaction supplies a commit row.
    engine_deadline = deadline.within(started, PROBE_S if record is None else ACT_S)
    reply = run_act(home, engine_deadline, "commit", row.ref, host, session,
                    seat=record.seat_id if record else None, head=row.head)
    if record is None:
        if reply.outcome not in ("deny", "held") and not (
            reply.outcome == "unavailable" and reply.code in ("seat-found-unavailable", "unanswerable")
        ):
            return 0
    elif reply.status == 0 and reply.outcome == "allow":
        return 0
    return _engine_refusal(reply)


def _hook(args) -> int:
    deadline = Deadline(time.monotonic() + GIT_DEADLINE_S)
    if not any(marker in os.environ for marker in _MARKERS):
        return 0
    if args.git_hook == "reference-transaction" and args.state != "prepared":
        return 0

    table = guardrail.table()
    home = Path(os.environ.get("HOME", ""))
    ids = [(host, os.environ[var]) for host, var in _HOST_IDS if os.environ.get(var)]
    if "CODEX_THREAD_ID" in os.environ and not os.environ.get("CODEX_SESSION_ID"):
        ids = []
    if "CLAUDECODE" in os.environ and not os.environ.get("CLAUDE_CODE_SESSION_ID"):
        ids = []
    if not home.is_absolute():
        ids = []

    try:
        data = sys.stdin.read()
        rows = (((row, None) for row in _push_rows(data, table)) if args.git_hook == "pre-push"
                else _commit_rows(data, deadline))
        for row, started in rows:
            verdict = _judge(row, table, home, ids, deadline, started)
            if verdict:
                return verdict
    except (OSError, ValueError):
        return _unavailable("unanswerable")
    return 0


def _build(commands):
    hook = commands.add_parser("hook")
    nested = hook.add_subparsers(dest="git_hook", required=True)
    prepared = nested.add_parser("reference-transaction")
    prepared.add_argument("state")
    push = nested.add_parser("pre-push")
    push.add_argument("remote")
    push.add_argument("url")
    for parser in (prepared, push):
        parser.set_defaults(handler=_hook)


HOOK_GROUP = CommandGroup("hook", _build)
