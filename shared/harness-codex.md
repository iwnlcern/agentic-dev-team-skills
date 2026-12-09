# Codex harness notes

Read this when your harness is OpenAI Codex (CLI, IDE extension, or cloud).
Claude Code is this kit's default harness and has no such file.

## Skill loading

- Codex discovers skills from `.agents/skills` (project) or `~/.agents/skills` (user); `~/.codex/skills` still resolves but is deprecated.
- There is no Skill tool on this host; invoke a skill explicitly with `$<skill-name>` or by reading its `SKILL.md` directly.
- Frontmatter beyond `name` and `description` is inert on this host: `allowed-tools` and skill-local hook metadata are not enforced here, so every gate they would back binds behaviorally instead.

## Subagents and review panels

- Current Codex releases enable subagent workflows by default; the control is `agents.enabled` in `~/.codex/config.toml`, default `true`.
- When delegation is disabled or unavailable on this host, run review panels inline and sequentially, one lens at a time.

## Git and sandbox realities

- A workspace-write Codex sandbox can block `.git` writes; when that happens `git status --short` cannot run and the protocol's `unavailable — <reason>` form applies.
- Sandboxed wrapper tooling on this host can mask byte diffs; prefer `/usr/bin/git`, `cmp`, `sha256sum`, or direct file reads for evidence-grade comparison.
- Detached HEAD in a managed Codex sandbox means branch/push/PR are unavailable; commit the work and report, so the operator can finish through the host's own controls.

## Relay lint

If `PreToolUse` fails to start, Codex lets the tool call through.
Input to an existing shell through `write_stdin` does not trigger `PreToolUse` again.
Git hooks still run for marked commits and pushes when installed and invoked by Git.
See `protocol.md` § Authority check before acting for the binding points and guide.

- Plugin-route installs ship the relay-write adapter through `hooks/hooks.json`; Codex asks to approve the hook when it or its script bytes are first encountered and again whenever they change, which includes every kit update.
- Manual installs and users who decline that prompt run the linter before every handoff: `<skills-root>/tools/relay lint <absolute-draft-path>`, where `<skills-root>` is the directory the skills were installed into.

## Instructions files

- `AGENTS.md` is this host's default project-instructions file, concatenated root-downward with closer files refining earlier ones; `CLAUDE.md` is not read unless configured via `project_doc_fallback_filenames`.

## Relay delivery

The v3 connection contract is DD-v3-adapter § 4.1–4.2; these steps describe that contract for the v3 release.

- Connect using `adt connect --key <key-path> [--switch]` with your existing seat key; do not register or replace a resumed seat.
- A window with no connection says `not connected — ask for your seat name and key` and rings for nothing.
- Connecting another window as the same seat moves delivery; the old window reports `relay: replaced by another window`.
  Changing seats in an already connected window requires `--switch`; the previous seat keeps its engine delivery position.
- Every ring prints at most 20 `TO` relays, oldest first.
  Use `adt connect --list` for the rest.
  CC supplies visibility and never rings.
- On Codex the window identity is `CODEX_THREAD_ID`.
  `startup`, `clear` and `fork` require connect in the new thread; `resume` and `compact` continue while the doorbell holds the window's lifetime lock.
- The Codex fork's `monitor` tool runs the doorbell.
  SessionStart supplies a start-the-monitor instruction whenever no doorbell holds that lock; check existing watches before starting another.
  Stock Codex uses the operator's handoff pointer fallback.
- The SessionStart hook disconnects a fresh conversation; it never connects a seat.
  The Stop drain checks undelivered `TO` rows using per-row claims; it does not watch between turns.
  Receipt parsing and the PostToolUse binding hook are removed by this contract; filing a relay does not connect or switch a seat.
- New or changed hooks require trust again: run `/hooks` after installing or upgrading and approve the shipped entries.
  On Codex, hook processes receive `session_id` on stdin; a monitor instruction supplies its session explicitly.
- Keep the terminal handoff pointer after every filing, including when delivery is unavailable.
  Follow the status and recovery instructions printed by the connected command; unexpected doorbell exit is reported to the operator for a window restart.
