---
name: iterm-seats
description: Use when the operator asks to open a v3-engine project's seats in iTerm, one tab per team and one pane per seat, or to open one team or one seat again after a crash.
---

# iTerm Seats

Use this skill when the operator asks you to open the seats of a v3-engine project in iTerm.
The script `iterm_seats.py` in this skill's folder does the work.
It uses only the Python standard library and drives iTerm through `osascript`.

The script reads one seat file and nothing else.
It calls no daemon and no relay command, and it writes no file.
It never opens, reads, copies or prints a key file, and it never lists a folder.
It never registers, issues, replaces or unseats a seat, and it never files a relay.

## The seat file

The operator or the top Planner keeps the seat file.
Its first line is `project PROJECT`, which names the v3 project.
Each other line is `ADDRESS KEY_PATH SKILL`: the two words that `adt seat claim`, `issue`, `replace` or `replace-top` printed, then the role skill to load.
ADDRESS has the form `TEAM.ROLE@PROJECT`, as the engine prints it.
Copy the key path exactly as that command printed it. It must be absolute.
Blank lines and lines that start with `#` are skipped everywhere, also before the first line.

```text
project PROJECT
v3.orchestrator-planner@PROJECT KEY_PATH_PRINTED_FOR_THIS_SEAT adt-orchestrator:orchestrator-planner
v3-kit.planner@PROJECT KEY_PATH_PRINTED_FOR_THIS_SEAT adt-orchestrator:pair-planner
```

These lines give no pane, and the table shows each one as left out with its reason:

- a line whose project is not the file's project: "other project";
- a line with a retired role word, `pair-planner` or `pair-implementer`: "retired role word";
- a line whose key path is not absolute: "relative key path", because each pane starts in the repository folder;
- every line of an address that the file names more than once: "repeated address", so that an old key never opens a pane;
- any other line that does not parse: "malformed line N".

## Where each seat goes

The role words are the engine's: `planner`, `implementer`, `reviewer`, and the orchestrator, master and domain pairs.

1. Each team gets one tab, titled with the team.
   Teams that hold a master role come first, then teams that hold an orchestrator role, then the other teams in the confirmed team order.
2. A team `TEAM-b` whose only seat is `implementer` is the second builder of team TEAM, when TEAM is in the file.
   Otherwise `TEAM-b` is a team of its own.
3. In every tab, the right column holds the planners.
   The left column holds, top to bottom, the reviewers, the first builder, then the second builder.
   A tab with planners only, or with no planner, puts its seats in one full-width column.
4. The last tab is a plain shell in the repository folder.

The table and the layout show each placed seat's address without `@PROJECT`.

The skill always opens a new iTerm window and never changes an existing window.
Tab titles and pane names follow what the shell or client sets, so the confirmation table and the printed layout are the record of which pane holds which seat.

## Procedure

1. Ask the operator for the seat file path, and for any relay that every seat must read, for example a resume notice.
2. Show the table:
   `python3 <skill-folder>/iterm_seats.py table SEAT_FILE`
3. Tell the operator to leave out every seat that another session holds now, because only one session acts for a seat.
   Leave out the seat of this session too.
4. Apply each change line that the operator gives, with one `--set` for each line, and show the table again:
   `python3 <skill-folder>/iterm_seats.py table SEAT_FILE --set '3 make=codex effort=high' --set '2 out'`
5. When the operator confirms the whole table, open the window from the repository folder with the same `--set` lines:
   `python3 <skill-folder>/iterm_seats.py open SEAT_FILE --set ... --read RELAY`
   Open nothing before the operator confirms.
6. Report the layout that the script printed.

## Change lines

- `N key=value ...` changes row N. `ADDRESS key=value ...` does the same by address.
- `all key=value ...` changes every row.
- `N out` leaves out row N. `N in` puts it back.
- `order TEAM ...` sets the team order. Teams that the line does not name follow in name order. Master teams and orchestrator teams still come first.

The values are:

- `make`: `claude` or `codex`.
- `model` and `effort`: `default`, or a value of letters, digits, `.`, `-` and `_` only.
- `mode`: `stock`, or `bypass` for the client's flag that skips permission prompts.

The defaults are make `claude`, model and effort `default`, and mode `stock`.
Mode `stock` adds no flag, so the client's own permission settings decide what runs without a prompt.
A value left at `default` adds no flag to the command line.

## Each pane

Each pane starts in the repository folder and runs its client with the seat's start prompt as its first prompt.
The prompt names the full address, the role, the project, the role skill, the repository folder, the key path and the connect command.
It tells the seat to read its boot relay if it has filed nothing, or else its own latest relays.

## One team or one seat

To open a crashed seat or team again, add `--team TEAM` or `--seat ADDRESS` to `open`. ADDRESS may omit `@PROJECT`.
One team opens as one tab in a new window.
One seat opens as a one-pane window.

## Without iTerm

When iTerm is not present, or the host is not macOS, `open` prints every command line and the layout, and opens nothing.
`--dry-run` prints the same on any host.
