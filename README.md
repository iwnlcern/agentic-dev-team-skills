# agentic dev team skills

A kit of skills for running software work as a **team of agents** instead of one agent one-shotting a
diff. It's a coordination protocol, not a runtime — it defines roles, phase boundaries, who's allowed
to do what, how agents hand work off, and what counts as evidence. It rides on top of whatever host
and method skills actually do the work.

## How it works

Most agent tooling is optimized for fast one-shotting: one agent, one context, ship the diff.
Multi-agent setups mostly just parallelize that — more agents one-shotting at once — and inherit the
same failure mode: context fragments across agents, decisions get made on partial views, and
plausible-but-wrong work survives because every checker shares the author's blind spots and the
deadline.

This is the opposite bet. It separates planning, implementation, and review authority; makes roles
cross-check each other's work; and turns every substantive handoff into a compact, inspectable
artifact (a "relay") so the governing team and the human stay in control. A two-seat pair is the
smallest unit. Higher tiers decompose, route, commission, and arbitrate work across nested teams.

## What's inside

### Four-tier vocabulary

The tier lives in the role word; there is no separate tier field.

| Tier | Seats | Who implements in the codebase |
|---|---|---|
| Pair | Pair Planner and Pair Implementer | Pair Implementer |
| Orchestrator | Orchestrator Planner and Orchestrator Reviewer | Downstream Pair Implementers |
| Domain | Domain Planner and Domain Reviewer | Commissioned sub-team Pair Implementers |
| Master | Master Planner and Master Reviewer | Commissioned sub-team Pair Implementers |

Legacy bare forms remain valid and class at pair tier: `Planner`, `Implementer`, and `Reviewer` are
pair-tier equivalents. Review panels are ephemeral lenses, not addressable roles. Naming buys
clarity, not enforcement — every seat retains disk-write authority.

#### Master tier — what v2.9 does and does not claim

v2.9 claims the proven mechanics: decomposition/routing, commissioning, an arbitration round trip,
ledgers, and charters. It does not claim these provisional boundaries are mechanically enforced:

1. nested-run lineage is declared, not verified — interim: sub-teams answer up via relays with the authorizing dispatch named in the local charter, escalations thread through named dispatch dirs, an unauthorized child trail is caught by reconciliation, not by a gate;
2. downward ruling distribution remains explicit — follow `adopt_ruling` in `tools/relay_engine/supersede.py` for the mechanical effect of an adopted parent ruling; continue the amendment cascade by relay (auto-delivered to armed seats, hand-relayed otherwise) and operator retire-and-reboot of stale sessions;
3. no containment — tier words state who implements; nothing confines a seat's writes.

### Three nested plugins, eleven skills

Each higher plugin contains the complete lower-tier bundle, so installing one plugin is enough for
that tier and everything below it.

| Plugin | Skills in its generated bundle |
|---|---|
| `adt-pair` | `pair-planner`, `pair-implementer`, `design-grill`, `sprint-doc-setup`, `iterm-seats` |
| `adt-orchestrator` | Everything in `adt-pair`, plus `orchestrator-planner`, `orchestrator-reviewer` |
| `adt-master` | Everything in `adt-orchestrator`, plus `domain-planner`, `domain-reviewer`, `master-planner`, `master-reviewer` |

Every generated role skill carries its adjacent `protocol.md` and tier-specific shared assets. The
repository's canonical `skills/` and `shared/` directories are the semantic sources for the
generator.

Plus **`tools/`** — the relay engine and `relay lint`, which checks relay structure rather than claim truth, the generator and host adapters.
See [tools/TESTING.md](tools/TESTING.md) for the checks and their fixture matrices.

Current version: v2.9.7 — four-tier vocabulary, three nested plugins, canonical-source generator.

## Install

The generated trees under `plugins/` are the only install artifact. Add the repository as a Claude
Code marketplace, then install the tier you need:

```text
/plugin marketplace add iwnlcern/agentic-dev-team-skills
/plugin install adt-pair
/plugin install adt-orchestrator
/plugin install adt-master
```

Manual/drop-in: copy `plugins/adt-<tier>/skills/*` into the host skills root and
`plugins/adt-<tier>/tools/`, `plugins/adt-<tier>/vendor/`, and
`plugins/adt-<tier>/LICENSES/` alongside. The generated tree is itself the drop-in bundle.
For Claude Code the user skills root is `~/.claude/skills/`; the auto-lint hook setup is
documented in `tools/adapters/README.md`.

- Codex: install via the plugin route, same repository, no separate artifact (verified 2026-08-20
  on codex-cli 0.149.0 for adt-pair, adt-orchestrator, and adt-master):

  ```text
  codex plugin marketplace add iwnlcern/agentic-dev-team-skills
  codex plugin add adt-<tier>@agentic-dev-team-skills
  ```

  Codex discovers `.claude-plugin/marketplace.json` and `.claude-plugin/plugin.json` natively, so
  the Claude Code marketplace layout serves both hosts unchanged, with skill adjacency intact.
  Fallback (air-gapped installs, or any other `.agents/skills` host): copy
  `plugins/adt-<tier>/skills/*` into `.agents/skills/` (project) or `~/.agents/skills/` (user), and
  `plugins/adt-<tier>/tools/` to `~/.agents/skills/tools/`; `~/.codex/skills` remains a working
  deprecated destination. Manual copy needs no manifest (filesystem discovery:
  https://learn.chatgpt.com/docs/build-skills).

Do not install the canonical `skills/` dirs directly. They are sources, not install artifacts;
installing them directly ships broken skills (no adjacent `protocol.md`).

### Host and Git hooks

Every plugin tier ships host hooks for `PreToolUse`, `PostToolUse`, `PostToolUseFailure`, `SessionStart`, `SessionEnd`, `Stop`.
Install the Kit's Git hooks with `adt hooks install --checkout PATH`.
Check the current checkout with `adt hooks status`.
Use `adt hooks status --checkout PATH` to check a different checkout.

See [Authority hooks and their limits](tools/adapters/README.md#authority-hooks-and-their-limits).
A project whose `core.hooksPath` points to another folder is refused at hook setup, and its commits are not checked until it returns to Git's default hooks folder.
A checkout where `adt hooks install` has not run has no kit Git hooks, so its commits are not checked; registering a checkout does not install them.

After clearing, branching, or forking a host session, connect again with `adt connect --key PATH`.

### Migrating existing installs

The rename `agentic-dev-team-skills` → `adt-orchestrator` is content-preserving. Automatic migration
requires Claude Code ≥ v2.1.193. Upgrade Claude Code first, then run:

```text
/plugin marketplace update
```

Clients below that floor must uninstall `agentic-dev-team-skills` and install `adt-orchestrator`
manually. For managed or enterprise installations, an administrator must update `enabledPlugins`
from the old plugin name to `adt-orchestrator`.

Manual installs migrate by renaming the skill dirs (skill-dir names now equal role words):

- historical `agent-pair-planner` → `pair-planner`
- historical `agent-pair-implementer` → `pair-implementer`

## Upgrade

Install a kit update once, at a point where every seat can restart, then work through these in order.

Before you upgrade, stop the engine with `adt engine stop` and approve the stop in the terminal.
If you run adt engine status, stop or start, or adt console open, at the very moment the engine is starting, it can once give a wrong answer or fail; run it again after the engine has started.

Install the upgrade.

- A running session keeps the plugin version it started with, so restart a root's seat sessions before restarting that root's daemon; a daemon on the newer kit refuses older seats with `E-VERSION-MISMATCH`.
- `codex plugin add` deletes the previous version's cache while running Codex seats still use it, whereas Claude Code keeps each version folder that a running session still uses, marking it with per-session files in that folder's `.in_use` directory; restart Codex seats as soon as Codex is updated.
- Codex holds every kit hook after every kit update ("plugin contents changed; hook approval required"); approve them again with `/hooks` in each Codex seat.
- A resumed Codex session runs no hook until its first turn, so type once in it before expecting its relay watch to re-arm.
- Under macOS's stock `/usr/bin/python3` (3.9) the bind hook exits 0 and records nothing, so put Python 3.11 or newer first on `PATH` before starting sessions.

Then start the engine again with `adt engine run --store-root ROOT --project-id ID` in the operator terminal.

Each Git stub calls `~/.adt/bin/adt hook`, so a Kit update changes Git hook behavior without reinstalling the hooks.
Changed Codex plugin hooks still need the approval described above.

Remove the Kit's Git hooks with `adt hooks remove --checkout PATH`.
The two registration refusals below leave the hooks in place.
Other checks that refuse before removal begins also leave the hooks in place.
These include the checkout path, Git resolution, checkout lock, moved-checkout, and registration-file checks.
After a `refused: could not access the checkout` or `error:` line, run `adt hooks status --checkout PATH` to see which hooks remain.

- `refused: this checkout is registered, so its hooks stay; the operator unregisters it from their own terminal first`
- `refused: the engine is not running, so I cannot tell whether this checkout is registered; start it, then run this again`

Recovery from a version mismatch, hook trust and the watcher are covered in [the adapter guide](tools/adapters/README.md).

## Usage

For a managed run, start the top Planner's session as described in [Start your first project](#start-your-first-project).
For a hand-authored run on the 2.9.7 relay engine only, open each session with its role skill.
In a v3 run, carry the relay ID to its exact `TO` seat when automatic delivery is unavailable.
Read the relay with `adt read RELAY_ID`.
For the 2.9.7 relay engine only, carry a file-first handoff to its exact `TO` seat when automatic delivery is unavailable.
Treat `CC` as context only.

The smallest unit is one pair-tier team: two agent sessions, one loaded with `pair-planner` and the
other with `pair-implementer`. The Pair Planner audits, designs, writes the locked plan, and reviews
implementation evidence. The Pair Implementer independently audits, reviews the plan, executes only
after an explicit dispatch, and performs adversarial review.
Neither side self-approves.
The engine stores each substantive handoff as a relay that either seat can read by id if addressed.

A typical run:

1. Run `sprint-doc-setup` once to scaffold the sprint tree — `docs/sprints/active/YYYY-MM-DD-<topic>/`.
2. Boot each session into its role: load the role skill, apply `protocol.md`, and act only within the
   seat and phase addressed to it.
3. Work moves phase by phase — AUDIT → DESIGN (optionally `design-grill`) → DESIGN-REVIEW → PLAN → plan review →
   dispatch → implementation → adversarial review → merge gate.
   Start each handoff with a lint-clean relay draft.
4. Connect with `adt connect --key PATH` before you submit.
   Add `--switch` to change seats in a connected window.
   Use `adt connect --key PATH --without-monitor-tool` for Codex without the monitor tool.
   For explicit host sign-in, use `adt sign-in --host HOST --host-session-id ID --key PATH`.
   Lint the draft, then submit it separately.

   ```sh
   adt lint DRAFT
   adt submit DRAFT
   ```

   A clean lint result checks the draft but does not guarantee admission or prove its claims.
   Submission deduplication is permanent.
   Use the relay id in the receipt with `adt read RELAY_ID`.
   A bare `adt read` works in a connected window and returns `no_session` elsewhere.
   Every ring prints at most 20 `TO` relays (DD-v3-adapter § 4.1–4.2).
   Use `adt connect --list` for the rest.
   Keep the terminal handoff pointer for seats using the fallback.

Running more than one pair at once is what the orchestrator roles are for: `orchestrator-planner`
decomposes and routes work across pair-tier teams, and `orchestrator-reviewer` adversarially checks
the orchestrator itself — its decomposition, routing, and relays. The domain and master tiers add
spec-of-record ownership, commissioned sub-teams, and cross-domain arbitration without moving
implementation into governance seats.

## Start your first project

1. Open a fresh session with the team's top Planner skill.
   Give it the project and team names.
   For a child team, also give it the parent's team name.
2. The top Planner runs `adt seat claim ROLE --project NAME --team TEAM [--parent TEAM]` before running `adt connect --key PATH` with the printed key path.
   One claim can create a project and its first team.
3. The top Planner files one boot relay to each seat it issues in its own team.
   It runs `adt seat issue SEAT_ADDRESS --skill PLUGIN:SKILL --boot RELAY_ID` after filing the relay.
   Open the next session with the printed boot file.
   The boot file gives the role skill, address, connect command, and read command.
   It grants no work authority.
4. To open another team, use a fresh session and the launch line from its parent Planner.
   The new team's Planner must claim before you can send it a work relay.

### Limits

1. After a top planner's window dies without signing out, a new session cannot take its seat until you unseat the dead one, on the page or at the terminal, or replace its key with `adt seat replace-top`.
2. A project whose creation was finished by a restore, with no claim, has no team and no top planner until a session claims one.
3. A new project's first team at pair, domain or master level has no reviewer by default: each of its design and plan claims waits in your queue as a verification item 15 minutes after its review is requested, which you can waive there, and each of its pull requests waits for your go-ahead, which you can give without review.
   In an existing project the service can also use the project's sole eligible orchestrator reviewer, even in another team.
4. Until Authority's guard is built, an agent already working as another seat is not stopped from running `adt seat claim`.
5. Any program running as your account can read a seat's key file, an agent included.

## Running the engine

Before the first start, run `adt operator install-check` once to install the kit's password check.
Use your own password if the installation asks for one.
Your account must be an administrator.

In the operator terminal, run `adt engine run --store-root ROOT --project-id ID`.
Use your home folder's `.adt` directory for `ROOT`.
Use your own account password when the kit's check asks for it.
Keep that terminal open while the engine serves.
On the first run for a new store, add `--initialize --project-name NAME`.

Run `adt engine status` to read the engine state.
Add `--store-root PATH` to select a store other than the default.
If you run adt engine status, stop or start, or adt console open, at the very moment the engine is starting, it can once give a wrong answer or fail; run it again after the engine has started.

Run `adt engine stop` to record a stop and stop serving if the engine is running.
Stopping the engine is the operator's own act.
Approve the stop in the terminal when prompted.
If you run adt engine status, stop or start, or adt console open, at the very moment the engine is starting, it can once give a wrong answer or fail; run it again after the engine has started.

Run `adt engine start` to clear a recorded engine stop when the status tells you to.
Approve the change in the terminal when prompted.
This command does not start a down engine in the alpha.
Use the attended run command printed for an eligible project.
If the engine is already running, it reports “The engine is running. Nothing changed.”
If you run adt engine status, stop or start, or adt console open, at the very moment the engine is starting, it can once give a wrong answer or fail; run it again after the engine has started.

Run `adt console open` to open the operator page for a serving store.
If the selected store is unavailable, check the operator launch terminal for the refusal.
If you run adt engine status, stop or start, or adt console open, at the very moment the engine is starting, it can once give a wrong answer or fail; run it again after the engine has started.

If a lifecycle command refuses and refers you to this section, check the reason it printed.

- If sudo does not ask for a password, the kit cannot tell that you asked for the action.
  Use a sudo rule that requires a password for the kit's check.
- Your account is not allowed to run the kit's password check with sudo.
  Your account's sudo rule must allow the helper.
- The kit's password check runs a Python that an account other than root can change, or its first line cannot be read.
  Run `adt operator install-check` again; it selects a safe Python, and if it finds none it lists each candidate path and why it failed.
  If it lists a path, make that path owned by root and not writable by group or others, or install or update the system Python, then run it again.
  The first line of `/opt/adt-operator/operator-check` names the Python the check uses.
- The store's machine database could not be opened.
  The command cannot stop or start the engine in this case.
  Nothing changed.

The status command distinguishes five states.

- **Running.** “The engine is running (process {pid}).”
  It can also report that the store is held.
  Follow the printed remedy for that hold.
- **Stopped.** “The engine is stopped since {time}.”
  Follow the printed start instruction to clear the recorded stop, then use the attended run command.
- **Down.** “The engine is not running.”
  Use the printed attended run command if the store has a project that can start it.
  If the state could not be established, repeat the status command.
- **Not answering.** “The engine (process {pid}) is not answering.”
  This status does not give a start command.
- **Busy.** The store is in use or the engine is still starting.
  Repeat the status command after the delay or after the process finishes, as the status tells you.

This alpha has no start at login.
This alpha has no command that starts an engine for a store outside your home's .adt folder.

## Stores and restores

Never put a store file or a project's approval folder back by hand, whether the engine is running or stopped; to go back to an earlier copy, stop the engine and restore through the restore steps, which report what the restore removed.
In this alpha the restore steps are not available; they come with the full release.

- To record a project and its 2.9.7 roots for migration, run `adt store migrate start PROJECT ROOT [ROOT ...]`.
  Supply the project name and each 2.9.7 root.
- To continue an existing migration, run `adt store migrate continue JOB`.
- To put a project back after cutover and before its first v3 write, run `adt store migrate undo JOB`.
- To put back a stopped project migration before cutover, run `adt store migrate cancel JOB`.

Use the migration job ID for `JOB`.
These commands accept `--store-root PATH` to select the store.

The migration commands can print these refusals, with the job, project or phase filled in where shown.

- The project name {project} is already reserved.
- Migration {job} already holds this project.
- The reservation for project {project} changed before migration could start.
- Migration {job} has already started moving the project and cannot be rebuilt.
- The saved legacy folder for migration {job} could not be verified.
- The Store changed for migration {job}.
- Undo requires a completed cutover, not {phase}.

If an engine holds the store, the migration command prints “Stop the engine first: adt engine stop”.
If you run adt engine status, stop or start, or adt console open, at the very moment the engine is starting, it can once give a wrong answer or fail; run it again after the engine has started.

A cancellation refusal or retry can print these lines.

- This job cannot be put back with migration cancel. The store restore comes with the full release.
- Run adt store migrate cancel {job} again; if it stops again the same way, the store restore comes with the full release.
- There is no migration job {job}.
- Migration {job} has not begun moving the project, so there is nothing to cancel.
- Migration {job} has finished moving the project; use adt store migrate undo {job} instead.
- Migration {job} was already cancelled.
- Migration {job} was already undone; there is nothing to cancel.
- Cancellation of {job} has started; run adt store migrate cancel {job} again.
- Project {project} has v3 work since the move, so cancel cannot put it back.
- Once the cause above is cleared, run adt store migrate cancel {job} again.
- Settle or wait out these items, then run adt store migrate cancel {job} again.
- Migration {job} cannot be cancelled while {other} holds {scope}.
- Migration {job} cannot be put back safely from its current state.
- Undo of {job} has nearly finished; run adt store migrate undo {job} again to finish it.
- Cutover of {job} has nearly finished; run adt store migrate continue {job} again to finish it.

If a folder changed, the refusal names its path and the reason it could not be put back.
The reason can be “The original folder could not be verified.”

If a source cannot be set aside safely, the refusal names its path and the reason.
The reason can be one of these lines.

- It is not an ordinary file.
- It is owned by another user.
- A destination name is already taken.
- It is on a different file system.
- Permission to read or verify the file was denied.
- It could not be verified.

Nothing was changed in either case.

Restoring a whole store from a backup comes with the full release.
`adt store unmark JOB` refuses in the alpha with “No completed restore offers to put back the 2.9.7 folders for job {job}.”
No restore report exists in this alpha to offer the legacy folders.

## Requirements

- **Superpowers is not needed.** Each role skill states the practices it relies on, and the Planner skills read a trimmed brainstorming reference vendored with the kit.
  Keeping Superpowers enabled still adds its `using-superpowers` start-of-session text (3,192 bytes in Superpowers 7.0.0) to every session.
- **Python 3.11 or newer** — required as the first `python3` on `PATH` by the engine entry points `tools/adt` and `tools/relay` and the Python host-adapter entry points in `tools/adapters/`.
  The skills can report that optional linting is unavailable; those Python entry points still require the interpreter.
  Install the generated `tools/` directory under your skills root, or point at it however your host resolves skills.
- **Git 2.47 or newer** — required for the engine's repository and worktree operations.
- **Desktop notifications are optional.** The engine attempts them only when started with `adt engine run --store-root ROOT --project-id ID --bridge-port PORT`.
  - macOS: the built-in `osascript` at `/usr/bin/osascript`.
  - Linux: `notify-send` at `/usr/bin/notify-send`, with a desktop notification service running to show it.
  - Other operating systems: the engine serves without notifications.

## License

Apache-2.0 — see `LICENSE`.
The vendored `grill-me` skill under `vendor/mattpocock/grill-me/` is MIT © 2026 Matt Pocock; its license is `LICENSES/mattpocock-skills-MIT.txt`.
The vendored brainstorming reference `vendor/obra/superpowers/brainstorming.md` is modified from Superpowers 7.0.0 and is MIT © 2025 Jesse Vincent; its license is `LICENSES/obra-superpowers-MIT.txt`.

## Status

Personal project. I use it, I tweak it, no promises. The rule I hold myself to: if something in here
doesn't change an agent's behavior under pressure, it isn't load-bearing and it gets cut.
