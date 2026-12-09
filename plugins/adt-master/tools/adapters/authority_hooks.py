"""Authority decisions for the Git hooks. All subprocesses share one budget."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from typing import Literal, TYPE_CHECKING

from relay_engine import errors, guardrail, strings

from . import seat_record

if TYPE_CHECKING:
    from relay_engine.adt_cli import CommandGroup


PRETOOLUSE_DEADLINE_S = 12.0
GIT_HOOK_DEADLINE_S = 12.0
AFTER_MERGE_DEADLINE_S = 10.0
PROMPT_DEADLINE_S = 5.0
WAITING_LINE_AFTER_S = 2.0
ACT_MAX_S = 10.0
ACT_MARGIN_S = 0.5
PROBE_MAX_S = 1.0
PROBE_MARGIN_S = 0.5
TARGET_READ_MAX_S = 3.0
TARGET_READ_MARGIN_S = 1.5
_REFUSAL = 10  # The installed stub translates a printed refusal to Git's 1.
_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID")
_HOST_IDS = (("claude-code", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_SESSION_ID"))
_OBJECT_ID = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")
_ACT_EFFECTS = frozenset(("commit", "pr-merge", "lookup"))
_PROBE_OPEN = frozenset(("no-service", "connect-refused", "deadline", "fault"))


@dataclass(frozen=True)
class Who:
    kind: Literal["unmarked", "unanswerable", "seat", "none"]
    host: str | None = None
    host_session_id: str | None = None
    seat_id: str | None = None
    seat_address: str | None = None


def _git_ids(environ: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    if "CODEX_THREAD_ID" in environ and not environ.get("CODEX_SESSION_ID"):
        return ()
    return tuple((host, environ[key]) for host, key in _HOST_IDS if environ.get(key))


def _marking_and_record(host: str, payload: Mapping[str, object], *,
                        home: Path | None) -> tuple[Who, seat_record.SeatRecord | None]:
    session = payload.get("session_id")
    if (host not in ("claude-code", "codex") or not isinstance(session, str) or not session
            or home is None or not home.is_absolute()):
        return Who("unanswerable"), None
    try:
        record = seat_record.read(host, session, home=home)
    except (seat_record.SeatRecordUnreadable, OSError, ValueError):
        return Who("unanswerable", host, session), None
    if record is None:
        return Who("none", host, session), None
    return Who("seat", host, session, record.seat_id, record.seat_address), record


def marking_from_host_input(host: str, payload: Mapping[str, object], *, home: Path | None) -> Who:
    return _marking_and_record(host, payload, home=home)[0]


def marking_from_git_env(environ: Mapping[str, str], *, home: Path | None) -> Who:
    if not any(marker in environ for marker in _MARKERS):
        return Who("unmarked")
    ids = _git_ids(environ)
    if len(ids) != 1:
        # Two IDs require the separate engine lookups in _judge.
        return Who("unanswerable")
    (host, session), = ids
    return marking_from_host_input(host, {"session_id": session}, home=home)


@dataclass(frozen=True)
class Decision:
    step: int
    action: Literal["pass", "refuse", "ask-seat", "probe-commit", "probe-merge", "lookup"]
    code: str | None = None


def decide(who: Who, row: guardrail.Match | None, no_seat: str | None,
           transient_bypass: bool, *, table: Mapping | None = None) -> Decision:
    kind = who.kind
    if kind == "unmarked":
        return Decision(1, "pass")
    if kind == "unanswerable":
        return Decision(2, "refuse", "unanswerable")
    if row is None:
        return Decision(7, "pass")
    effect = "hook-bypass" if transient_bypass else row.effect
    data = (guardrail.table() if table is None else table)["effects"].get(effect, {})
    codes = data.get("hook_codes", ())
    code = codes[0] if codes else "unanswerable"
    if effect == "hook-disable":
        return Decision(3, "refuse", code)
    if effect == "commit":
        return Decision(4, "probe-commit") if kind == "none" else Decision(5, "ask-seat")
    if no_seat == "pass":
        if effect == "pr-merge":
            return Decision(3, "probe-merge") if kind == "none" else Decision(5, "ask-seat")
        return Decision(3, "lookup" if kind == "none" else "refuse", code)
    return Decision(6, "refuse", code)


@dataclass(frozen=True)
class Deadline:
    start: float
    total_s: float
    clock: Callable[[], float] = time.monotonic

    @property
    def end(self) -> float:
        return self.start + self.total_s

    def left(self) -> float:
        return max(0.0, self.end - self.clock())

    def within(self, started: float, limit: float, margin: float) -> "Deadline":
        end = min(self.end, started + limit + margin)
        return Deadline(self.start, end - self.start, self.clock)

    def share(self, max_s: float, margin_s: float) -> float:
        return max(0.0, min(max_s, self.left() - margin_s))


@dataclass(frozen=True)
class Child:
    status: int | None
    stdout: bytes = b""
    problem: str | None = None


def _run(argv: list[str], deadline: Deadline, limit: float, *,
         margin: float = PROBE_MARGIN_S, waiting: bool = False,
         cwd: str | None = None, environ: Mapping[str, str] | None = None) -> Child:
    budget = deadline.share(limit, margin)
    if budget <= 0:
        return Child(None, problem="deadline")
    end = time.monotonic() + budget
    env = {key: value for key, value in (os.environ if environ is None else environ).items()
           if not key.startswith("GIT_")}
    try:
        child = subprocess.Popen(
            argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except (OSError, ValueError):
        return Child(None, problem="fault")
    try:
        if waiting and end - time.monotonic() > WAITING_LINE_AFTER_S:
            try:
                out, _ = child.communicate(timeout=WAITING_LINE_AFTER_S)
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
class ActResult:
    exit: int | None
    line: Mapping[str, object] | None
    problem: str | None = None

    @property
    def row(self):
        return self.line or {}

    @property
    def code(self):
        return self.row.get("code")

    @property
    def outcome(self):
        return self.row.get("outcome")


def run_act(argv: Sequence[str], *, deadline_ms: int, launcher: Path,
            deadline: Deadline | None = None, waiting: bool = False,
            cwd: str | None = None, environ: Mapping[str, str] | None = None) -> ActResult:
    args = list(argv)
    try:
        if args.count("--effect") != 1 or args[args.index("--effect") + 1] not in _ACT_EFFECTS:
            return ActResult(None, None, "fault")
    except IndexError:
        return ActResult(None, None, "fault")
    margin = ACT_MARGIN_S if waiting else PROBE_MARGIN_S
    limit = deadline_ms / 1000
    if deadline is None:
        deadline = Deadline(time.monotonic(), limit + margin)
    child = _run([str(launcher), "act", *args, "--deadline-ms", str(deadline_ms)],
                 deadline, limit, margin=margin, waiting=waiting, cwd=cwd, environ=environ)
    try:
        row = json.loads(child.stdout)
    except (ValueError, UnicodeError, RecursionError):
        row = None
    if not isinstance(row, dict):
        return ActResult(child.status, None, child.problem or "fault")
    return ActResult(child.status, row, child.problem)


def _ask(home: Path, deadline: Deadline, effect: str, ref: str, host: str, session: str,
         *, seat: str | None = None, head: str | None = None) -> ActResult:
    limit, margin = (PROBE_MAX_S, PROBE_MARGIN_S) if seat is None else (ACT_MAX_S, ACT_MARGIN_S)
    budget_ms = int(deadline.share(limit, margin) * 1000)
    if budget_ms <= 0:
        return ActResult(None, None, "deadline")
    argv = ["--effect", effect, "--checkout", os.getcwd(), "--ref", ref,
            "--host", host, "--host-session", session]
    if head is not None:
        argv.extend(("--head", head))
    argv.extend(("--no-record",) if seat is None else ("--seat", seat))
    return run_act(argv, deadline_ms=budget_ms, launcher=home / ".adt/bin/adt",
                   deadline=deadline, waiting=seat is not None)


def unavailable_line_args(code: str) -> tuple[str, str, str, str]:
    from relay_engine import slips

    if code not in slips.UNAVAILABLE_CODES:
        code = "fault"
    reason, remedy = slips.unavailable_words(code)
    return code, reason, remedy, "operator"


def _unavailable(code: str) -> int:
    return _refusal(*unavailable_line_args(code))


def refusal_lines(code: str, reason: str, remedy: str, unblocker: str) -> str:
    return f"refused: {reason} ({code})\nnext: {remedy}; ask {unblocker} if you cannot"


def _refusal(code: str, reason: str, remedy: str, unblocker: str) -> int:
    print(refusal_lines(code, reason, remedy, unblocker), file=sys.stderr)
    return _REFUSAL


def _refuse_row(code: str, seat: str | None = None) -> int:
    if not code.startswith("authority."):
        return _unavailable(code)
    try:
        reason, remedy, unblocker = errors.hook_words(code)
    except KeyError:
        stem = "error-authority-" + code.removeprefix("authority.")
        reason, remedy, unblocker = strings.render(stem + "-cause"), strings.render(stem + "-remedy"), "operator"
    if code == "authority.protected-ref-push" and seat is not None:
        reason = f"{reason} ({seat})"
    return _refusal(code, reason, remedy, unblocker)


def _engine_refusal(reply: ActResult) -> int:
    if reply.outcome == "unavailable" and isinstance(reply.code, str):
        return _unavailable(reply.code)
    fields = [reply.row.get(key) for key in ("code", "reason", "remedy", "unblocker")]
    if all(isinstance(word, str) and word and word.splitlines() == [word] for word in fields):
        return _refusal(*fields)
    return _unavailable(reply.problem or "fault")


def _probe_clear(reply: ActResult) -> bool:
    return (reply.exit == 3 and reply.outcome == "no-seat"
            or reply.exit == 4 and isinstance(reply.code, str) and reply.code in _PROBE_OPEN
            or not reply.row and reply.exit not in (5, 6))


def _reachable(head: str, deadline: Deadline) -> bool:
    result = _run(["git", "rev-list", "--max-count=1", head, "--not", "--all"], deadline, PROBE_MAX_S)
    return result.status == 0 and result.stdout == b""


def _commit_rows(data: str, deadline: Deadline):
    updates = []
    for line in data.splitlines():
        fields = line.split()
        if len(fields) != 3:
            continue
        _, head, ref = fields
        if _OBJECT_ID.fullmatch(head) and set(head) != {"0"}:
            updates.append((head, ref))
    branch_heads = {head.lower() for head, ref in updates if ref.startswith("refs/heads/")}
    for head, ref in updates:
        if ref == "HEAD":
            if head.lower() in branch_heads:
                continue  # That branch judges the same new value in this transaction.
        elif not ref.startswith("refs/heads/"):
            continue
        # Leave time for the probe even when the reachability query stalls.
        started = deadline.clock()
        query = deadline.within(started, PROBE_MAX_S / 2, PROBE_MARGIN_S)
        if not _reachable(head, query):
            yield guardrail.Match("commit", ref=ref, head=head), started


def _push_rows(data: str, table: dict):
    for update in guardrail.parse_prepush(data):
        if guardrail.protected(update.remote_ref, table["protected_refs"]):
            yield guardrail.Match("protected-push", ref=update.remote_ref)


def _judge(row: guardrail.Match, table: dict, home: Path, ids: Sequence[tuple[str, str]],
           deadline: Deadline, started: float | None) -> int:
    if not ids:
        return _unavailable("unanswerable")
    people = [marking_from_host_input(host, {"session_id": session}, home=home)
              for host, session in ids]
    if any(who.kind == "unanswerable" for who in people):
        return _unavailable("unanswerable")
    if len(ids) == 2:
        replies = [
            _ask(home, deadline.within(started, PROBE_MAX_S, PROBE_MARGIN_S)
                 if index == 0 and started is not None else deadline,
                 "lookup", row.ref, host, session)
            for index, (host, session) in enumerate(ids)
        ]
        if all(_probe_clear(reply) and (who.kind == "none" or reply.exit == 3)
               for reply, who in zip(replies, people)):
            return 0
        return _unavailable("unanswerable")
    (host, session), = ids
    who, = people
    no_seat = table["effects"].get(row.effect, {}).get("no_seat")
    decision = decide(who, row, no_seat, False, table=table)
    if decision.action == "refuse":
        return _refuse_row(decision.code or "unanswerable", who.seat_address)
    if decision.action == "pass":
        return 0
    if decision.action == "lookup":
        reply = _ask(home, deadline, "lookup", row.ref, host, session)
        if _probe_clear(reply):
            return 0
        if reply.exit == 6 and reply.outcome == "seat":
            seat = reply.row.get("seat_address") or reply.row.get("seat") or reply.row.get("seat_id")
            if isinstance(seat, str) and seat and seat.splitlines() == [seat]:
                return _refuse_row(decision.code or "unanswerable", seat)
        return _engine_refusal(reply)
    assert started is not None  # Only reference-transaction supplies a commit row.
    limit, margin = ((PROBE_MAX_S, PROBE_MARGIN_S) if who.kind == "none" else (ACT_MAX_S, ACT_MARGIN_S))
    engine_deadline = deadline.within(started, limit, margin)
    reply = _ask(home, engine_deadline, "commit", row.ref, host, session,
                 seat=who.seat_id, head=row.head)
    if who.kind == "none":
        if reply.outcome not in ("deny", "held") and not (
            reply.outcome == "unavailable" and reply.code in ("seat-found-unavailable", "unanswerable")
        ):
            return 0
    elif reply.exit == 0 and reply.outcome == "allow":
        return 0
    return _engine_refusal(reply)


def _hook(args) -> int:
    if not any(marker in os.environ for marker in _MARKERS):
        return 0
    try:
        if args.git_hook == "reference-transaction" and args.state != "prepared":
            return 0
        start = args.git_launch_started
        deadline = Deadline(time.monotonic() if start is None else start, GIT_HOOK_DEADLINE_S)
        table = guardrail.table()
        home = Path(os.environ.get("HOME", ""))
        ids = _git_ids(os.environ) if home.is_absolute() else ()
        data = sys.stdin.read()
        rows = (((row, None) for row in _push_rows(data, table)) if args.git_hook == "pre-push"
                else _commit_rows(data, deadline))
        for row, started in rows:
            verdict = _judge(row, table, home, ids, deadline, started)
            if verdict:
                return verdict
    except Exception:
        return _unavailable("unanswerable")
    return 0


def _build(commands, started):
    def pre_tool_use(args):
        from .pre_tool_use import run_cli
        return run_cli(args.host, started=started)

    hook = commands.add_parser("hook")
    nested = hook.add_subparsers(dest="git_hook", required=True)
    prepared = nested.add_parser("reference-transaction")
    prepared.add_argument("state")
    push = nested.add_parser("pre-push")
    push.add_argument("remote")
    push.add_argument("url")
    for parser in (prepared, push):
        parser.set_defaults(handler=_hook, git_launch_started=started)
    pre = nested.add_parser("pre-tool-use")
    pre.add_argument("--host", choices=("claude-code", "codex", "auto"), default="auto")
    pre.set_defaults(handler=pre_tool_use)


def git_hook_group(started: float | None) -> "CommandGroup":
    from relay_engine.adt_cli import CommandGroup
    return CommandGroup("hook", lambda commands: _build(commands, started))


def __getattr__(name: str):
    # The host entry imports the shared policy, not the service-backed CLI.
    if name == "HOOK_GROUP":
        group = git_hook_group(None)
        globals()[name] = group
        return group
    raise AttributeError(name)
