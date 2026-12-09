# Agentic Dev Team Adapters

Adapters are optional host hardening. They do not replace the protocol; they make the protocol's mechanical checks run at the right host event.

## Install or refresh the shared root first

Use this staged replacement for an initial install or every refresh of the shared-root `tools/` tree.
Set `candidate_tools` to an absolute path to the candidate tree.
For a Codex-host standalone install, set `skills_root` to `$HOME/.agents/skills`; `~/.codex/skills` still resolves for Codex skill discovery but is deprecated.
The hooks find the linter only through `RELAY_LINT_SKILLS_ROOT`, as described below.

```bash
(
set -eu
candidate_tools="/absolute/path/to/candidate/tools"
skills_root="$HOME/.claude/skills"
active_tools="$skills_root/tools"
mkdir -p "$skills_root"
next_tools="$(mktemp -d "$skills_root/.tools.next.XXXXXX")"
backup_tools="$(mktemp -d "$skills_root/.tools.previous.XXXXXX")"
rmdir "$next_tools" "$backup_tools"
cp -R "$candidate_tools" "$next_tools"
if [ -e "$active_tools" ] || [ -L "$active_tools" ]; then
  mv "$active_tools" "$backup_tools"
else
  backup_tools="none"
fi
mv "$next_tools" "$active_tools"
printf 'active=%s\nbackup=%s\n' "$active_tools" "$backup_tools"
)
```

The candidate is copied to a unique sibling before the active name changes, so the replacement cannot nest `tools/tools` or retain files absent from the candidate.
When an active tree exists, the printed `.tools.previous.*` path is the recoverable previous tree; restore it by moving the failed active tree aside and renaming that backup to `tools`.

`<skills-root>` means the skills root the installed skill tree was resolved from — each generated plugin tree ships its own `tools/`.
Both hooks lint with the engine CLI, `python3 "$RELAY_LINT_SKILLS_ROOT/tools/relay" lint <file>`, when `$RELAY_LINT_SKILLS_ROOT/tools/relay` and `$RELAY_LINT_SKILLS_ROOT/tools/relay_engine/` are present.
When `RELAY_LINT_SKILLS_ROOT` is unset, that root defaults to `$HOME/.claude/skills`.
There is no other location: when the engine CLI is absent, the hooks report the relay `UNLINTED` and exit 2, and a `relay-lint.py` in any older location is never run.
A manual install whose shared root is not `$HOME/.claude/skills`, such as a Codex standalone install under `$HOME/.agents/skills`, sets `RELAY_LINT_SKILLS_ROOT` in each hook command.
They do not probe `relay-lint` on `PATH`.
The write-time hook honors `RELAY_LINT_MAX_DRIFT_MINUTES` (widened authoring-drift tolerance) and `RELAY_LINT_NO_FRESHNESS=1` (skip the freshness check when editing an existing older relay); both default to the strict posture.

## Distribution and activation

Generated plugin bundles ship the relay-write hooks declaration alongside the relay engine and adapter scripts.
The `claude-code/` directory name records the scripts' origin host and payload dialect; these scripts form one dual-host adapter set for Claude Code and Codex.
Plugin-route installs discover `hooks/hooks.json` from the plugin root.
Manual Claude Code installs instead merge `claude-code/settings-snippet.json` after staging `tools/` into the shared skills root.

### Plugin-route pinning and manual-install resolution

Follow `tools/adapters/plugin-hooks.json` for plugin-route pinning: its linter and relay-guard commands assign `RELAY_LINT_SKILLS_ROOT`, while monitor commands pass `--plugin-root`.
The hook therefore uses the byte-matched linter and relay engine shipped in the same plugin version instead of wandering to a stale shared root.
The command-scoped assignment does not modify the user's environment.

Manual installs resolve the linter as documented above, from the configured shared root only.
A marketplace update does not refresh a separately installed shared-root `tools/` copy, so manual users must repeat the staged replacement after updating.

### Consent and migration

Codex presents a content-hash trust prompt when a plugin hook or its script content is first encountered or changes, and a kit update changes it every time.
Codex re-hashes each plugin bundle when a hook runs, so after every kit update each kit hook fails with "plugin contents changed; hook approval required" until it is approved again with `/hooks` (measured at the 2.9.7 install).
Declining keeps the hook disabled; lint every relay manually before handoff as documented in `harness-codex.md`.
Claude Code applies its own plugin-install consent flow.

After switching to the plugin route, remove the legacy entries copied from `settings-snippet.json` from the host settings.
Leaving both routes enabled can produce duplicate lint attempts or advisories.

Verify a refreshed route with its own executable before use:

```bash
<plugin-root>/tools/relay version
# or, for the shared Claude Code route:
$HOME/.claude/skills/tools/relay version
```

The command reports the kit, engine fingerprint, and resolved install path.
If a client and daemon report incompatible kit or fingerprint identities, record operations refuse with `E-VERSION-MISMATCH`.
For an old client and new daemon, refresh the client and retry while leaving the daemon running.
For a new client and old daemon, use only legacy `status` or `daemon stop` compatibility to stop the old daemon, then refresh and restart the daemon before retrying.
The engine README gives the full mixed-generation recovery walk-through.

## Shipped adapter: dual-host relay-write hooks

Files:

```text
tools/adapters/claude-code/relay-lint-posttooluse.sh
tools/adapters/claude-code/bash-relay-guard.sh
tools/adapters/claude-code/settings-snippet.json
tools/adapters/claude-code/test-adapter.sh
tools/adapters/plugin-hooks.json
```

Merge the JSON from `settings-snippet.json` into `~/.claude/settings.json` only for a manual Claude Code install after installing `tools/` to the shared skills root.
The snippet invokes each hook as `bash <script>`, so it does not depend on a script's execute bit surviving the copy or extraction.

`route_path` in `tools/adapters/claude-code/relay-lint-posttooluse.sh` decides which Write/Edit/MultiEdit paths are linted, including the `.engine/` draft exemption.
It also extracts relay targets declared by apply-patch envelopes delivered through the Bash or native patch payload forms.
A file whose exact basename is `INDEX.md` is not a relay: the engine renders it, so the hook routes it out before any lint and exits 0.
Other relay Markdown files use explicit-file lint.

The Bash event runs the normalizer and guard additively, without suppression or duplicate elimination.
The guard recognizes literal relay-root writes using redirection, `tee`, `cp`, or `mv`.
When exactly one existing relay Markdown target can be resolved, the guard lints it with the same linter resolution as the normalizer; an `INDEX.md` target exits 0 unlinted.
Multiple, unresolved, or backgrounded targets receive a generic manual-lint advisory without a filename lint claim.

Coverage is observable when the linter is invoked on the exact relay target or when an explicit noisy `UNLINTED` advisory directs manual lint.
A clean target correctly produces silent exit 0 after linting.
Overlapping normalizer and guard coverage can produce duplicate attempts or advisories, which are accepted to avoid silent ownership loss.
Both hooks return exit 2 feedback when advisory attention is needed, distinguish relay-lint failures from linter execution failures, and leave the protocol gates authoritative.

### Host event asymmetry

Claude Code runs the additive Bash handlers for both `PostToolUse` and `PostToolUseFailure`.
Codex recognizes `PostToolUse` and silently ignores the unknown `PostToolUseFailure` key because its hook-event field set is closed without unknown-field denial.
Consequently, a failed Codex Bash command receives no failure-path hook advisory, while successful native patch and Bash events retain their write-time coverage.

Run the hermetic test before enabling:

```bash
bash tools/adapters/claude-code/test-adapter.sh
```

The test builds a temporary skills root from this candidate's `tools/`.
It preserves coverage for clean relay, dirty relay, dirty tripwire relay, non-relay path, non-md relay-root file, `INDEX.md` targets left unlinted, missing-linter degradation (a legacy `relay-lint.py` is never used), and broken-linter attribution.
It also covers literal Bash relay writes, patch-envelope extraction, non-relay writes, heredoc INDEX routing, unresolved move destinations, interpreter residuals, backgrounded writes, write-then-fail delivery, multiple relay targets, exact-basename file routing, additive handler behavior, and the shipped Bash registration under both host events.

## Authority hooks and their limits

The authority `PreToolUse` hook ships in every plugin tier, and the after-merge and prompt hooks do not yet ship.
The tool-name matcher covers every tool for which the host delivers a `PreToolUse` event.
It does not make a host deliver events for unsupported tool paths.

A project that sets `core.hooksPath` to a folder other than the clone's own `hooks` is refused at setup with `hooks_dir_elsewhere`.
To use the kit there, return the project to Git's default hooks folder first.
Until then the kit cannot check commits there, but the host's `PreToolUse` hook still checks a marked caller's visible protected push or pull-request merge where the host hook runs.
A checkout where `adt hooks install` has not run has no kit Git hooks, so its commits are not checked; registering a checkout does not install them.
A non-Git client does not run Git hooks, and the kit detects nothing through those hooks on that path.
The hook-bypass checks for a push with verification disabled and transient changes to `core.hooksPath` match visible command text for a seat, and a no-seat session passes those checks.
Persistent writes to `core.hooksPath` are refused for marked sessions where the host sees the write.

A project's existing saved hook runs first for every caller with its own duration, as it did before the kit was installed.
A saved hook that never returns still holds the Git command.
A marked caller with no local seat record is probed and can still be refused.
With one host identity, a no-record commit, protected-push or pull-request merge probe passes if the engine finds no seat or does not answer.
A stopped engine or a timeout can leave the probe without a reply.
Deleting the local record from the agent's own shell is the caller's act, not a kit step.
A caller with deliberately removed session markers is read as unmarked.
A seat's helper with its own host session ID, such as nested `claude -p`, is read as no seat until it signs in.
That Claude Code helper runs the plugin hooks unless started with `--bare`.
A Codex subagent is not such a helper and uses the root session ID.
A new host session ID from clearing, branching, or forking is read as no seat until the session connects.

The tool classifier tracks `cd` but not `pushd`, so a source-only push after `pushd` can be checked against the session's original directory, while the installed Git pre-push hook sees the actual destination.
Any `remote.<name>.push` entry makes a source-only push unparsed for every remote, including remotes that do not have a push entry of their own.
With remapping configuration, a definite protected source-only push is refused or reaches the authorization lookup without a destination ref.
In a host with a persistent shell, such as an existing interactive Codex shell, the hook does not see Git configuration variables exported by a previous tool call.

Codex input sent to an existing interactive shell by `write_stdin` does not run `PreToolUse` again.
Installed Git hooks still check a marked caller's new commits and pushes to a protected branch there when Git invokes them, but that input path does not guard a `gh` or API pull-request landing.
After a kit update, Codex does not run the changed plugin hooks until they are re-approved in `/hooks`.
The Git hooks still run during that gap.
Codex lets the tool call through when a host hook fails to start, times out, or fails without returning the blocking exit and reason.
The hook's in-script fault handling covers exceptions only once the script starts.

A session started from inside the other assistant (a Claude Code session started in a Codex session's terminal, or the reverse), whether it is an agent's helper or a signed-in agent, cannot make a commit or `git push` to a protected branch while either session is an agent's; start agents from a plain terminal.
Its other acts are judged as its own: a helper's as yours, an agent's against its go-ahead.
A displaced or unseated session with a record is refused whether the engine is up or down.
A seat's pull-request merge is refused with `authority.merge-target-unmeasured` if the target cannot be measured; a no-seat session passes unless the hook finds a seat.
When the host cannot be identified, `PreToolUse` refuses a command that matches a rule it checks with `unanswerable`.
A tool call the hook does not check passes.
On a Claude Code version where host identification fails its equality rule, the operator's own Claude Code session is refused its protected push, merge, and API writes to a protected branch, as every seat is, until a kit release fixes the rule.

The sign-in census counts a direct constant `"session.sign-in"` argument and calls to a function or method named `sign_in`.
It does not find an operation name hidden in a payload or variable.
It recognizes `seat_record.transaction(…)` and the unaliased bare `transaction(…)` imported from `tools.adapters.seat_record`, and it does not follow other aliases.
An earlier write is a line-order check inside the transaction's `with` block, using the bound name's `.write(…)` or `seat_record.write(…)`; it is not a check of execution order.
The census checks no sign-in call in a file listed in `SIGN_IN_STANDINS`, including any stand-in added by Task 3, so it would not see a real client added to one.
The stand-in files are the paths in `SIGN_IN_STANDINS` in `tools/adapters/tests/test_seat_record.py`, with the reason for each entry beside it.
In `tools/relay_engine/api_protocol.py` only the calls inside `_session_sign_in` itself are excused, so the census would not see that function sign in a host session itself.
It also exempts the direct call inside `ApiClient.sign_in`, but counts callers of that method.
The removal census checks `unlink`, `remove`, `rmtree`, `rename`, and `replace` calls on paths it classifies as session records.
It considers a method's receiver or an argument to a bare function or an `os`, `shutil`, or `pathlib` function.
It recognizes paths built by `record_path` or `sessions_dir`, strings containing `.adt/sessions`, expressions with the `.adt` folder as the right operand of `/`, and names bound to any of these.
It follows only a plain or annotated name assignment in the same scope, not aliases.
A path made by `TemporaryDirectory` is scratch unless its name was previously classified as a record, and a `.tmp-` constant marks the writer's temporary.

The host hook matches visible input, not effects hidden in scripts, aliases or query files.
The host hook does not see a later script read a refused key file.
The shell matcher checks a literal path without resolving symlinks, while for supported structured inputs the hook resolves the input path.
A tool that only lists the entries in a refused folder does not trigger that folder's content-read rule.
A disabled Git hook checks no Git event.
Workflows and browser merges have no prevention from these hooks.
Externally armed automatic landings have no prevention at execution.
GitHub event records and host transcripts are after-the-fact evidence for these routes, not prevention.
A classifier match does not prove an installed hook ran.

## Adapter family design

### Auto-lint at relay-write time — shipped

Evidence: transport-compliant relays with freelanced bookkeeping repeatedly reached review. The linter catches the drift when run; this adapter makes it run when relay files are written.

### Adapter residuals — known limits

The Bash advisory guard recognizes literal paths only; variable/`cd`-relative paths, interpreter one-liners, `sed -i`, `git apply`/`checkout`, symlinked roots, and backgrounded-command final state are not verified; advisory coverage, not containment.

Any `.md` under a directory named `relays/` may draw a non-blocking advisory even when it is not a relay; this is bounded by the hooks' exit-2 feedback posture.

Notebook tooling and other host channels remain outside these hooks. The Write/Edit hook matches `*.md` under `.relays/` or `relays/` by convention, so `.markdown` files are skipped. Protocol gates and explicit relay-lint runs remain authoritative.


### Git-state enforcement against silent merges — designed, deferred

Evidence source: git state when available. Future host adapters can check for a merge-authorization relay with the same `DISPATCH_ID` before allowing a merge/push. The addressed `DISPATCH MERGE` protocol layer ships first; harness enforcement remains defense-in-depth until a post-token failure licenses implementation.

### Actor identity / forged FROM — designed, deferred

Truth-agnostic relay-lint cannot prove which process wrote a relay. Harness identity can use per-session relay-write namespaces and host identity hooks. No observed forged-FROM failure licenses implementation beyond the structural anti-self-authorization already shipped.

### Per-phase tool permissioning — designed, deferred

Hosts can map ROLE+PHASE to permission profiles: read-only for AUDIT/DESIGN/PLAN/PLAN-REVIEW, write only after valid dispatch, fold-write only on the PR branch, and merge under operator control. No new observed failure licenses a specific adapter in this package.

## Host-reality requirements

Adapters must state evidence source per condition. Code/worktree claims use git when available; relay-file existence and lint use filesystem paths because `.relays/` may be globally gitignored. If git is unavailable or sandbox-restricted, use `unavailable — <reason>` rather than fabricating proof.

Observed degraded-host realities: Codex workspace-write can block `.git` writes; `.relays/` can be gitignored; wrapper tooling can mask byte diffs. Evidence-grade comparisons use `/usr/bin/git`, `cmp`, `sha256sum`, or direct filesystem reads, not hooked wrappers.

Deployment drift remains on the watch list. A future adapter hardening turn may add a relay-lint version handshake. It keeps the cheaper rule: install `tools/` under the shared skills root and use `RELAY_LINT_SKILLS_ROOT` for hermetic tests and nonstandard installs.

## Shipped adapter: relay auto-delivery (`relay-monitor.py`)

Files: `tools/adapters/relay-monitor.py`, `window.py`, `window_record.py`, `hostlogs.py`, `plugin-monitors.json` (shipped as `monitors/monitors.json`), the three monitor hooks in `plugin-hooks.json`, and tests in `tools/adapters/tests/`.

The modes are `follow` (Claude Code plugin monitor or Codex fork monitor), `drain` (Codex Stop hook), `session-start`, `session-end`, `status`, and `operator`.
Connect the seat in its host window with `adt connect`.
The follower takes its seat and endpoint only from the connected record for that window and gets addressed arrivals from the service.
It does not take a seat from a filing, a submit receipt, shell text, a relay root, or environment overrides.
Until the window is connected, the follower delivers nothing and status and SessionStart say `not connected — ask for your seat name and key`.
If a host cannot start a monitor, use the operator's hand-off pointer to read the exact relay.

The note under `${TMPDIR:-/tmp}/adt-relay-monitor/<session>.json` records follower readiness and diagnostics.
The follower uses a separate lifetime window lock and the service's delivery state, rather than an INDEX cursor in the note.
At turn end, Codex Stop resumes the connected window from its private record, claims addressed relays from the service, and acknowledges them only after writing the Stop output.
Stop never reads INDEX or uses `ADT_SEAT`, `ADT_RELAY_ROOT`, or `ADT_RELAY_ANCHOR` to choose a seat.
On the fork, a connected window without a doorbell gets a conditional re-arm instruction once per absence episode.
Set `ADT_CODEX_FORK=0` for a stock host to suppress the Stop output.
Operator scan independently reads the requested local INDEX for operator notifications.
It cannot connect a window.

```text
relay-monitor: <word>[: <reason>] seat=<s|-> root=- cursor=<legacy-cursor|-> binding=<window|none> window=<key|-> doorbell=<kit>@<sha> client=<id> daemon=<id>[ engine=no-answer] updated=<stamp> pending-ends=<n|-> credential-failed=<n|->[ delivery-retry=<reason>][ identity=mismatch]
[pending-end unreadable: <path as a JSON string>]
[remedy: <one line>]
[not connected — ask for your seat name and key]
```

The readiness words are `not-started` (no live owner or recorded exit), `starting` (the lock holder and leader record do not yet agree), `waiting-for-binding` (a live leader has not armed delivery), `armed` (the live leader has armed delivery), and `unavailable` (a recorded delivery fault or exit).
Status displays the connected window's seat and does not infer a relay root from a stale note.
Status fields escape terminal controls and non-ASCII characters.
Use `python3 <plugin-root>/tools/adapters/relay-monitor.py status --session <session-id>` to inspect the status.
Set `--host` or `ADT_HOST` when you need to choose the host explicitly.
A dash in the pending-end or credential-failed counts means status could not finish counting within its deadline.

Test instrumentation (read once at import, default off): `ADT_TEST_SINK_ACCEPT` caps the bytes the follower's delivery sink accepts, so tests can force an output stall.

Operator notifications on macOS: run `python3 <plugin-root>/tools/adapters/relay-monitor.py operator --root <run-root>` in a terminal, or install this launch agent as `~/Library/LaunchAgents/com.adt.relay-monitor.operator.plist` (validate with `plutil -lint`, load with `launchctl load`):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.adt.relay-monitor.operator</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/python3</string>
    <string>/Users/USER/.claude/plugins/cache/agentic-dev-team-skills/adt-orchestrator/VERSION/tools/adapters/relay-monitor.py</string>
    <string>operator</string><string>--root</string><string>/absolute/path/to/docs/sprints/active/RUN/.relays/RUN_ID</string>
  </array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/Users/USER/Library/Logs/adt-relay-monitor/operator.log</string>
  <key>StandardErrorPath</key><string>/Users/USER/Library/Logs/adt-relay-monitor/operator.err</string>
</dict></plist>
```

The stdout log is the durable record of notified rows; the notification itself is best-effort.

### One doorbell per window

A window is the agent process the seat runs in.
On Claude Code the window is discovered from the caller's ancestry and its Claude Code host records, `~/.claude/sessions/<pid>.json`.
On macOS and Linux, if an ancestor's host record matches its pid but not its start, the walk stops there and accepts that ancestor only if a same-host window record exists under its exact derived key.
On macOS, without that record, `adt connect` reports the mismatch and asks you to restart this Claude Code session, then run `adt connect`.
The structural fallback uses the first non-shell ancestor above the nearest run of shells when there is no host-record candidate.
On Linux the key is `cc-<pid>-l<ticks>-<boot-id>`, using kernel start ticks rather than a wall-clock start.
An already-connected Linux window survives a clock step by its exact stable key, never by an old Linux key.
On Linux, if the system clock changes after a Claude Code session starts and before it connects, `adt connect` asks you to restart that session; restart it, then run `adt connect`.
On a Linux host whose `/proc/stat` gives no boot time, every window not yet connected gets the restart text, and restarting does not help; no such host is known.
After installing 3.0, restart each running Claude Code session on macOS and Linux so every window runs the new doorbell.
On Linux, then run `adt connect` once in each session.
On macOS a valid key remains `cc-<pid>-<seconds>`, and on Codex the window remains `CODEX_THREAD_ID`.
`ADT_HOST` names the host; otherwise `CODEX_THREAD_ID` selects Codex, because a Codex environment can inherit `CLAUDE_CODE_SESSION_ID`.
A doorbell with no candidate keys on its session, but one with an unresolved candidate records `window-identity-unreadable` and does not start.
Every doorbell acquires the 2.9.7-compatible per-session `<session>.leader` lock without waiting before it attempts the window lock.
During the upgrade only, a 2.9.7 `status` or readiness call briefly takes the session lock, so a 3.0 doorbell starting at that moment stands aside until the session's next arm.
An extra doorbell that cannot acquire either lock exits 0 with no output and leaves the current owner alone.
`window=` in the status line names the window key, and `doorbell=` names the running doorbell's own kit version and the first eight hex digits of its `relay-monitor.py` sha256, taken from the doorbell's record rather than from the process running `status`.

### Doorbell exits

A doorbell exits when its Claude Code window is gone (the window's process has exited, or its pid now names a process with another start time) or when it receives SIGTERM, SIGHUP or SIGINT, including during its own startup.
Each exit prints exactly one line on stdout, `relay-monitor: stopped: window gone` or `relay-monitor: stopped: terminated`, records the exit in the note, frees the window lock before the session lock, and exits 0.
A stopping doorbell writes no further arrival, and an arrival it wrote after the stop request is offered again by the next doorbell, so a stop loses no arrival and can repeat one.
The window's exit is reported by the kernel (kqueue on macOS, a pidfd on Linux), so an idle doorbell starts no process to check it; the window's start time is read once, from the kernel, when the doorbell starts.
Python's own startup and the compilation of the whole doorbell script come before its stop handlers are installed.
A SIGTERM in that interval takes its default action: no `stopped:` line, raw return code -15 (shell status 143), and this process has created no runtime state yet.
The interval grows with machine load.
An engine outage is not an exit: the doorbell keeps polling.

### Bounded status

`status` and SessionStart make every read under one 1.3 s deadline, with the engine's identity checks under a shared 1.0 s part of it, so both return well within 2 s on a wedged engine, a hung `ps` or a busy note; an engine check that runs out of its share shows `daemon=-` with `engine=no-answer` and a remedy naming the direct command.
Neither opens, takes or tests the session lock, takes the window lock, or waits on the note's lock: the note is read whole without it, and a write that cannot get it within 0.1 s is skipped.
Process start times come from the kernel (`proc_pidinfo` on macOS, `/proc` on Linux), so these paths start no `ps` where the kernel answers.
On Linux the window lookup also reads each ancestor's parent and name from `/proc`, so a host without `ps` still finds its window; macOS reads them from `ps`.
Status can show a window as not started while a 2.9.7 doorbell is still running in it; that doorbell ends when the window ends.
The connected window's ready endpoint is checked with the service's bounded discovery handshake.
Only legacy diagnostic results are cached in the note for 60 s per root and plugin root; a `no-answer` result is never cached.

### Host token logs

`python3 tools/adapters/hostlogs.py read --host <claude-code|codex> [--owners <file>] <path>...` prints one JSON object per turn from host logs: token counts and identifiers only, never message content.
`input` is uncached input on both hosts (Codex `input_tokens` minus `cached_input_tokens`), and `output` includes reasoning on both hosts.
Claude Code rows are one per `requestId`; `--owners` keeps a forked session's copied requests with the session that first owned them.
Within one read, a request copied into several sessions belongs to the session whose own first usage line is earliest, then to the file created first where the filesystem records creation times, then to the smaller session id.
Codex rows are one per `response_id`, keyed by the rollout's own thread (its first `session_meta`); a record naming another thread is a copy of that thread's record and is skipped; `.bak` rollouts are skipped and a rollout without a `token_usage_record` of its own is reported as missing.

### Host facts

These host behaviours were measured on this kit's hosts and govern installs and upgrades.

- Running sessions keep the plugin version they started with: Claude Code keeps the old tree under `.in_use`, so a kit update reaches a seat only when its session restarts.
- `/reload-plugins` reloads hooks and skills but starts no new plugin monitor, so a reloaded session's doorbell stays on the old version.
- Restart a root's relay daemon on the new kit only after that root's sessions restart; a daemon ahead of its sessions refuses their filings with `E-VERSION-MISMATCH`.
- `codex plugin add` replaces the plugin cache, deleting the previous version's tree while running Codex seats still execute from it; back the cache up first and restart or re-arm Codex seats right after.
- Codex re-approves kit hooks after each update (see Consent and migration).
- A watch started with Claude Code's Monitor tool, rather than as a plugin monitor, ends when its timeout expires, at most 30 minutes; re-arm it and read the root's `INDEX.md` for relays filed in the gap.
- One doorbell runs per window, and each doorbell exit prints one `relay-monitor: stopped:` line (above).
- On Claude Code 2.1.322, `--resume` and `--continue` in a headless `claude -p` run, and in-window `/resume`, keep or restore the resumed conversation's own host session id (source: `v3-adapter/SITREP-pair-planner-20261111-044515.md`).
- On Claude Code 2.1.322, `/clear`, in-window `/branch` and `--fork-session` in a headless `claude -p` run each make a new host session id (source: `v3-adapter/SITREP-pair-planner-20261111-044515.md`).
- On Claude Code 2.1.322, in-window `/branch` and headless `--fork-session` fire SessionStart with source `fork`, and that hook's input names no parent session (source: `v3-adapter/SITREP-pair-planner-20261111-044515.md`).
- On Claude Code 2.1.322, SessionEnd fires with reason `clear` before `/clear` and reason `resume` before in-window `/resume` and `/branch` while the window lives, and with reason `prompt_input_exit` on `/exit` (source: `v3-adapter/SITREP-pair-planner-20261111-044515.md`).
- On Claude Code 2.1.322, `/fork` was refused for the measured window's launch flags and remains unmeasured (source: `v3-adapter/SITREP-pair-planner-20261111-044515.md`).
- On Claude Code 2.1.322, an interactive launch with `--resume`, `--continue` or `--fork-session` remains unmeasured (source: `v3-adapter/SITREP-pair-planner-20261111-044515.md`).
