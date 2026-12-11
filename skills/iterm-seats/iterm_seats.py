#!/usr/bin/env python3
"""Open a v3-engine project's seats in a new iTerm window.

The script reads one seat file and nothing else.
The seat file's first line is ``project PROJECT``.
Each other line is ``ADDRESS KEY_PATH SKILL``: the address and the absolute key path
that the engine printed, as ``TEAM.ROLE@PROJECT KEY_PATH``, then the role skill.
The script never opens, reads, copies or prints a key file, and it never lists a folder.
It calls no daemon and no relay command, and it writes no file.

Subcommands:

* ``table SEAT_FILE`` prints the confirmation table.
* ``open SEAT_FILE`` opens the confirmed layout in a new iTerm window.
  With ``--dry-run``, or on a host without iTerm, it prints every command line and the layout, and opens nothing.

Each ``--set LINE`` applies one line of the operator's changes, in the grammar the table shows.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field, replace

# The v3 engine's role words (relay_engine.addresses.ROLE_WORDS) and its retired aliases.
PLANNER_ROLES = ("master-planner", "orchestrator-planner", "domain-planner", "planner")
REVIEWER_ROLES = ("master-reviewer", "orchestrator-reviewer", "domain-reviewer", "reviewer")
BUILDER_ROLES = ("implementer",)
ROLE_WORDS = PLANNER_ROLES + REVIEWER_ROLES + BUILDER_ROLES
RETIRED_ROLE_WORDS = ("pair-planner", "pair-implementer")

MAKES = ("claude", "codex")
MODES = ("stock", "bypass")
DEFAULT = "default"
VALUE_SHAPE = re.compile(r"[A-Za-z0-9._-]+\Z")
NAME_SHAPE = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
PROJECT_LIMIT = 32
TEAM_LIMIT = 64
SKILL_SHAPE = re.compile(r"[A-Za-z0-9._-]+(:[A-Za-z0-9._-]+)?\Z")
OTHER_PROJECT = "other project"
RETIRED_ROLE = "retired role word"
RELATIVE_KEY = "relative key path"
REPEATED = "repeated address"

# The fixed AppleScript source. Every command line, name and title reaches it
# only as an item of ``on run argv``; no data is ever put into this text.
APPLESCRIPT = (
    "on run argv",
    'tell application "iTerm"',
    "activate",
    "set w to (create window with default profile)",
    "set i to 1",
    "set firstTab to true",
    "repeat while i is less than or equal to (count of argv)",
    "set tabTitle to item i of argv",
    "set nLeft to (item (i + 1) of argv) as integer",
    "set nRight to (item (i + 2) of argv) as integer",
    "set i to i + 3",
    "if firstTab then",
    "set t to current tab of w",
    "set firstTab to false",
    "else",
    "tell w to set t to (create tab with default profile)",
    "end if",
    "set leftTop to current session of t",
    "if nRight > 0 then",
    "tell leftTop to set rightTop to (split vertically with default profile)",
    "end if",
    "set leftPanes to {leftTop}",
    "set lastPane to leftTop",
    "repeat (nLeft - 1) times",
    "tell lastPane to set lastPane to (split horizontally with default profile)",
    "set end of leftPanes to lastPane",
    "end repeat",
    "set rightPanes to {}",
    "if nRight > 0 then",
    "set rightPanes to {rightTop}",
    "set lastPane to rightTop",
    "repeat (nRight - 1) times",
    "tell lastPane to set lastPane to (split horizontally with default profile)",
    "set end of rightPanes to lastPane",
    "end repeat",
    "end if",
    "set n to count of leftPanes",
    "if n > 1 then",
    "try",
    "set total to 0",
    "repeat with k from 1 to n",
    "set total to total + (rows of (item k of leftPanes))",
    "end repeat",
    "repeat with k from 1 to n",
    "set rows of (item k of leftPanes) to (total div n)",
    "end repeat",
    "end try",
    "end if",
    "set n to count of rightPanes",
    "if n > 1 then",
    "try",
    "set total to 0",
    "repeat with k from 1 to n",
    "set total to total + (rows of (item k of rightPanes))",
    "end repeat",
    "repeat with k from 1 to n",
    "set rows of (item k of rightPanes) to (total div n)",
    "end repeat",
    "end try",
    "end if",
    "try",
    "set title of t to tabTitle",
    "end try",
    "set panes to leftPanes & rightPanes",
    "repeat with k from 1 to count of panes",
    "set s to item k of panes",
    "set name of s to (item i of argv)",
    "tell s to write text (item (i + 1) of argv)",
    "set i to i + 2",
    "end repeat",
    "end repeat",
    "end tell",
    "end run",
)


class Refused(ValueError):
    """An input the script refuses, with the reason for the operator."""


@dataclass(frozen=True)
class Choice:
    make: str = "claude"
    model: str = DEFAULT
    effort: str = DEFAULT
    mode: str = "stock"
    out: bool = False


@dataclass(frozen=True)
class Seat:
    number: int
    address: str  # as the engine printed it: TEAM.ROLE@PROJECT
    key: str
    skill: str
    role: str = ""
    team: str = ""  # the team of the address
    group: str = ""  # the team whose tab holds the seat
    second_builder: bool = False
    left_out: str = ""  # the reason when the seat gives no pane
    line: int = 0

    @property
    def name(self) -> str:
        """The address without @PROJECT, as the table and the layout show it."""
        return self.address if self.left_out else self.address.partition("@")[0]


@dataclass
class Plan:
    project: str
    seats: list[Seat]
    choices: dict[str, Choice] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Pane:
    address: str
    command: str


@dataclass(frozen=True)
class Tab:
    title: str
    left: tuple[Pane, ...]
    right: tuple[Pane, ...]


# ---------------------------------------------------------------- seat file

def parse_address(address: str) -> tuple[str, str, str] | None:
    """Return (team, role, project) for ``TEAM.ROLE@PROJECT``, or None if the token does not parse."""
    seat, at, project = address.partition("@")
    if not at or "@" in project:
        return None
    team, dot, role = seat.partition(".")
    if not dot or "." in role or not role:
        return None
    if not NAME_SHAPE.match(team) or len(team) > TEAM_LIMIT:
        return None
    if not NAME_SHAPE.match(project) or len(project) > PROJECT_LIMIT:
        return None
    if role not in ROLE_WORDS and role not in RETIRED_ROLE_WORDS:
        return None
    return team, role, project


def _content_lines(text: str):
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip() and not line.lstrip().startswith("#"):
            yield number, line


def parse_seat_file(text: str) -> Plan:
    """Parse the seat file. A line that gives no pane is kept as a left-out seat with its reason."""
    lines = list(_content_lines(text))
    if not lines:
        raise Refused("the seat file is empty; its first line must be: project PROJECT")
    first, head = lines[0][0], lines[0][1].split()
    if len(head) != 2 or head[0] != "project" or not NAME_SHAPE.match(head[1]) or len(head[1]) > PROJECT_LIMIT:
        raise Refused(f"line {first} of the seat file must be: project PROJECT")
    project = head[1]
    seats: list[Seat] = []
    for number, line in lines[1:]:
        fields = line.split()
        if len(fields) != 3:
            seats.append(Seat(0, f"line {number}", "", "", left_out=f"malformed line {number}", line=number))
            continue
        address, key, skill = fields
        found = parse_address(address)
        if found is None or not SKILL_SHAPE.match(skill):
            seats.append(Seat(0, address, "", "", left_out=f"malformed line {number}", line=number))
            continue
        team, role, seat_project = found
        reason = ""
        if seat_project != project:
            reason = OTHER_PROJECT
        elif role in RETIRED_ROLE_WORDS:
            reason = RETIRED_ROLE
        elif not os.path.isabs(key):
            reason = RELATIVE_KEY
        seats.append(Seat(0, address, key if not reason else "", skill, role=role, team=team, group=team,
                          left_out=reason, line=number))
    # The first word of every seat line counts toward a repeat, so that a malformed
    # replacement line still leaves out the old line of its address.
    counts: dict[str, int] = {}
    for _, line in lines[1:]:
        word = line.split()[0]
        counts[word] = counts.get(word, 0) + 1
    seats = [replace(s, key="", left_out=REPEATED) if counts.get(s.address, 0) > 1 and not s.left_out.startswith("malformed")
             else s for s in seats]
    seats = _second_builders(seats)
    placed = sorted((s for s in seats if not s.left_out), key=lambda s: (_group_rank(seats, s.group), _column_rank(s), s.name))
    others = [s for s in seats if s.left_out]
    numbered = [replace(s, number=n) for n, s in enumerate(placed + others, 1)]
    return Plan(project=project, seats=numbered)


def _second_builders(seats: list[Seat]) -> list[Seat]:
    """A team TEAM-b whose only seat is implementer is TEAM's second builder, when TEAM is in the file."""
    placed = [s for s in seats if not s.left_out]
    teams_in_file = {s.team for s in placed}
    out = []
    for seat in seats:
        base = seat.team[:-2]
        only = [s for s in placed if s.team == seat.team]
        if (not seat.left_out and seat.role == "implementer" and seat.team.endswith("-b") and base
                and base in teams_in_file and only == [seat]):
            seat = replace(seat, group=base, second_builder=True)
        out.append(seat)
    return out


def _tier(seats: list[Seat], group: str) -> int:
    roles = {s.role for s in seats if s.group == group and not s.left_out}
    if any(r.startswith("master-") for r in roles):
        return 0
    if any(r.startswith("orchestrator-") for r in roles):
        return 1
    return 2


def _group_rank(seats: list[Seat], group: str, order: list[str] | None = None) -> tuple[int, int, str]:
    position = order.index(group) if order and group in order else len(order or ())
    return _tier(seats, group), position, group


def _column_rank(seat: Seat) -> tuple[int, int, int]:
    """(column, group, role order): column 1 is the right, planner column."""
    if seat.role in PLANNER_ROLES:
        return 1, 0, PLANNER_ROLES.index(seat.role)
    if seat.role in REVIEWER_ROLES:
        return 0, 0, REVIEWER_ROLES.index(seat.role)
    return 0, 2 if seat.second_builder else 1, BUILDER_ROLES.index(seat.role)


def teams(plan: Plan) -> list[str]:
    """The tab teams in default order: master teams, then orchestrator teams, then the others, each by name."""
    groups = {s.group for s in plan.seats if not s.left_out}
    return sorted(groups, key=lambda g: _group_rank(plan.seats, g))


# ---------------------------------------------------------------- choices

def _target(plan: Plan, token: str) -> list[Seat]:
    if token == "all":
        return [s for s in plan.seats if not s.left_out]
    by_number = {str(s.number): s for s in plan.seats}
    by_address = {s.address: s for s in plan.seats}
    by_name = {s.name: s for s in plan.seats if not s.left_out}
    seat = by_number.get(token) or by_address.get(token) or by_name.get(token)
    if seat is None:
        raise Refused(f"no seat {token!r} in the table")
    if seat.left_out:
        raise Refused(f"seat {token} gives no pane: {seat.left_out}")
    return [seat]


def apply_line(plan: Plan, line: str) -> None:
    """Apply one change line: ``N|ADDRESS|all key=value ...``, ``N out``, ``N in`` or ``order TEAM ...``."""
    words = line.split()
    if not words:
        raise Refused("an empty change line")
    if words[0] == "order":
        known = teams(plan)
        named = words[1:]
        unknown = [t for t in named if t not in known]
        if unknown:
            raise Refused(f"no team {' '.join(unknown)} in this seat file; teams: {' '.join(known)}")
        if len(set(named)) != len(named):
            raise Refused("a team is named twice in the order")
        plan.order = named
        return
    targets = _target(plan, words[0])
    if len(words) == 1:
        raise Refused(f"no change given for {words[0]}")
    for seat in targets:
        choice = plan.choices.get(seat.address, Choice())
        for word in words[1:]:
            if word in ("out", "in"):
                choice = replace(choice, out=(word == "out"))
                continue
            key, eq, value = word.partition("=")
            if not eq:
                raise Refused(f"{word!r} is not key=value, out or in")
            if key == "make":
                if value not in MAKES:
                    raise Refused(f"make must be one of {', '.join(MAKES)}")
            elif key == "mode":
                if value not in MODES:
                    raise Refused(f"mode must be one of {', '.join(MODES)}")
            elif key in ("model", "effort"):
                if not VALUE_SHAPE.match(value):
                    raise Refused(f"{key} holds only letters, digits, '.', '-' and '_'")
            else:
                raise Refused(f"no value {key!r}; the values are make, model, effort and mode")
            choice = replace(choice, **{key: value})
        plan.choices[seat.address] = choice


def choice_for(plan: Plan, seat: Seat) -> Choice:
    return plan.choices.get(seat.address, Choice())


def team_order(plan: Plan) -> list[str]:
    """Master teams, then orchestrator teams, then the others; the order line orders within each."""
    return sorted(teams(plan), key=lambda g: _group_rank(plan.seats, g, plan.order))


# ---------------------------------------------------------------- command lines

def shell_word(text: str) -> str:
    """One single-quoted shell word; each single quote inside is written as '\\''."""
    return "'" + text.replace("'", "'\\''") + "'"


def start_prompt(plan: Plan, seat: Seat, repo: str, reads: list[str]) -> str:
    """The seat's start prompt, joined to one line."""
    lines = [
        f"You are seat {seat.address}, role {seat.role}, in project {plan.project}.",
        f"Load the {seat.skill} skill.",
        f"Project folder, always passed literally: {repo}",
        f"Your seat key, the only one you use: {seat.key}",
        f"Connect to relay delivery first: adt connect --key {seat.key}",
        "If you have filed nothing yet, read your boot relay next.",
        "If you have filed before, read your own latest relays and the evidence they name.",
    ]
    if reads:
        lines.append("Then read: " + ", ".join(reads) + ".")
    return " ".join(" ".join(line.split("\n")) for line in lines)


def client_argv(choice: Choice, prompt: str) -> list[str]:
    for value in (choice.model, choice.effort):
        if not VALUE_SHAPE.match(value):
            raise Refused("a model or effort value holds only letters, digits, '.', '-' and '_'")
    if choice.make == "claude":
        argv = ["claude"]
        if choice.model != DEFAULT:
            argv += ["--model", choice.model]
        if choice.effort != DEFAULT:
            argv += ["--effort", choice.effort]
        if choice.mode == "bypass":
            argv.append("--dangerously-skip-permissions")
    elif choice.make == "codex":
        argv = ["codex"]
        if choice.model != DEFAULT:
            argv += ["-m", choice.model]
        if choice.effort != DEFAULT:
            argv += ["-c", f"model_reasoning_effort={choice.effort}"]
        if choice.mode == "bypass":
            argv.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        raise Refused(f"make must be one of {', '.join(MAKES)}")
    return argv + [" ".join(prompt.splitlines())]


def command_line(repo: str, argv: list[str]) -> str:
    return "cd -- " + shell_word(repo) + " && " + " ".join(shell_word(word) for word in argv)


def seat_command(plan: Plan, seat: Seat, repo: str, reads: list[str]) -> str:
    return command_line(repo, client_argv(choice_for(plan, seat), start_prompt(plan, seat, repo, reads)))


# ---------------------------------------------------------------- layout

def _tab(title: str, seats: list[Seat], plan: Plan, repo: str, reads: list[str]) -> Tab | None:
    seats = sorted(seats, key=lambda s: (_column_rank(s), s.name))
    left = tuple(Pane(s.name, seat_command(plan, s, repo, reads)) for s in seats if _column_rank(s)[0] == 0)
    right = tuple(Pane(s.name, seat_command(plan, s, repo, reads)) for s in seats if _column_rank(s)[0] == 1)
    if not left and not right:
        return None
    if not left:
        left, right = right, ()
    return Tab(title, left, right)


def layout(plan: Plan, repo: str, reads: list[str], team: str | None = None, seat: str | None = None) -> list[Tab]:
    """The tabs of the new window, in order."""
    live = [s for s in plan.seats if not s.left_out and not choice_for(plan, s).out]
    if seat is not None:
        chosen = [s for s in plan.seats if seat in (s.address, s.name) and not s.left_out]
        if not chosen:
            raise Refused(f"no seat {seat} that gives a pane")
        s = chosen[0]
        return [Tab(s.name, (Pane(s.name, seat_command(plan, s, repo, reads)),), ())]
    if team is not None:
        if team not in teams(plan):
            raise Refused(f"no team {team} in this seat file")
        tab = _tab(team, [s for s in live if s.group == team], plan, repo, reads)
        if tab is None:
            raise Refused(f"every seat of team {team} is left out")
        return [tab]
    tabs: list[Tab] = []
    for name in team_order(plan):
        tab = _tab(name, [s for s in live if s.group == name], plan, repo, reads)
        if tab:
            tabs.append(tab)
    tabs.append(Tab("shell", (Pane("shell", "cd -- " + shell_word(repo)),), ()))
    return tabs


def osascript_argv(tabs: list[Tab]) -> list[str]:
    """The osascript call: fixed source in -e items, all data after it as argv."""
    argv = ["osascript"]
    for line in APPLESCRIPT:
        argv += ["-e", line]
    for tab in tabs:
        argv += [tab.title, str(len(tab.left)), str(len(tab.right))]
        for pane in tab.left + tab.right:
            argv += [pane.address, pane.command]
    return argv


# ---------------------------------------------------------------- output

def _role_label(skill: str) -> str:
    word = skill.rpartition(":")[2]
    if len(word) > 16:
        word = word.replace("-reviewer", "-rev.").replace("-planner", "-pl.")
    return word


def render_table(plan: Plan) -> str:
    placed = [s for s in plan.seats if not s.left_out]
    width = max([len(s.name) for s in plan.seats] + [24])
    out = [
        f"iterm-seats — project {plan.project} — {len(placed)} seats — window: new",
        "team order: " + " ".join(team_order(plan)),
        "",
        f"{'#':>2}  {'seat':<{width}}  {'role':<17}  {'make':<6}  {'model':<8}  {'effort':<7}  mode",
    ]
    for s in plan.seats:
        if s.left_out:
            out.append(f"{s.number:>2}  {s.name:<{width}}  left out: {s.left_out}")
            continue
        c = choice_for(plan, s)
        mode = "out" if c.out else c.mode
        out.append(
            f"{s.number:>2}  {s.name:<{width}}  {_role_label(s.skill):<17}  {c.make:<6}  {c.model:<8}  {c.effort:<7}  {mode}"
        )
    out += [
        "",
        "Change a row:  3 make=codex model=gpt-5 effort=high mode=bypass",
        "Change all:    all model=opus effort=high",
        "Leave out:     2 out",
        "Team order:    order " + " ".join(teams(plan)),
        "Open:          yes",
    ]
    return "\n".join(out) + "\n"


def render_layout(tabs: list[Tab]) -> str:
    out = ["window: new"]
    for n, tab in enumerate(tabs, 1):
        out.append(f"tab {n} {tab.title}")
        for side, panes in (("left", tab.left), ("right", tab.right)):
            for k, pane in enumerate(panes, 1):
                out.append(f"  {side} {k} {pane.address}")
                out.append(f"    {pane.command}")
    return "\n".join(out) + "\n"


def iterm_present() -> bool:
    if sys.platform != "darwin":
        return False
    return any(
        os.path.isdir(os.path.join(base, "iTerm.app"))
        for base in ("/Applications", os.path.expanduser("~/Applications"))
    )


# ---------------------------------------------------------------- main

def build_plan(seat_file: str, changes: list[str]) -> Plan:
    with open(seat_file, encoding="utf-8") as handle:
        plan = parse_seat_file(handle.read())
    for line in changes:
        apply_line(plan, line)
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="iterm_seats.py", description=__doc__.split("\n\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("table", "open"):
        p = sub.add_parser(name)
        p.add_argument("seat_file")
        p.add_argument("--set", action="append", default=[], metavar="LINE", help="one change line, as the table shows")
        if name == "open":
            p.add_argument("--repo", default=os.getcwd(), help="the repository folder; default: the current folder")
            p.add_argument("--read", action="append", default=[], metavar="RELAY", help="a relay every seat reads")
            p.add_argument("--dry-run", action="store_true")
            only = p.add_mutually_exclusive_group()
            only.add_argument("--team")
            only.add_argument("--seat")
    args = parser.parse_args(argv)
    try:
        plan = build_plan(args.seat_file, args.set)
        if args.command == "table":
            sys.stdout.write(render_table(plan))
            return 0
        repo = os.path.abspath(args.repo)
        tabs = layout(plan, repo, args.read, team=args.team, seat=args.seat)
    except (Refused, OSError) as error:
        print(f"iterm-seats: refused: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(render_layout(tabs))
    if args.dry_run:
        print("dry run: nothing opened")
        return 0
    if not iterm_present():
        print("iTerm is not present on this host: nothing opened")
        return 0
    result = subprocess.run(osascript_argv(tabs), check=False)
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
