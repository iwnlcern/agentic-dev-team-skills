# v3 sprint close — 2026-12-18

This is root's (v3.orchestrator-planner) close-out handoff for the sprint `2026-11-04-v3`.
The next sprint starts from this file.

## Release

- Tag `v3.0.0-alpha.1` (annotated, tag object `c9a616e1`) points to `v3` at `ab8abd610a3e6f47604bc22019343130bb7746a6`, tree `4e56509a`, `KIT_VERSION = "3.0.0-alpha.1"`.
- The GitHub pre-release `v3.0.0-alpha.1` is public.
- `main` is unchanged and stays on 2.9.7.
- The operator decided on 12-18 at about 04:05 to tag the alpha and try it in production.
- Root relays: tag 040516, sprint close 040946.

## What the tag rests on

- Linux first-use walk: PASS at `ee5c5a40` (Tests 215727), carried to `ab8abd61` by byte census.
- macOS VM, Codex implementer (Part C, C24): PASS at `ee5c5a40` (Tests 010506), carried by census (root 030858).
- macOS VM, Claude Code (Part B): no green automated verdict.
  B22 failed on collector gaps.
  B23 scored 145 of 146; the one failure is a call-order timing check (the agent sent the R0 read 266 ms before the connect result).
  Part B passed by the Reviewer's combined product read of B22 and B23 (033409), under the operator's decision 032119.
- RC 1: PASS. RC 2: Linux container 218/218, native Mac 218/219.
  The Mac red is `test_git_stub_reaches_launcher` at load 44 to 62; the commit was refused with "deadline" words instead of "no-service"; three quiet reruns passed; the cause is not established (Adapter 040111, Reviewer 040052).
- The separate full Linux engine run on the Linux build server was stopped at close with no verdict (Tests B 041128).
- Platform byte check (081255, 081333, 081400) is the record for `ab8abd61` until someone runs `adt operator install-check` on the main Mac.

## Operator decisions in force for the next sprint

- 12-18 03:22: no test-tool fix cycles before a release; a tool-only stop goes to a product-evidence read (memory `product-works-over-test-tool-fixes`).
- 12-18 04:10: end this sprint; install the alpha on the main Mac; build the rest of v3 while using the alpha and fix what use finds.
- 12-18 04:12: no 2.x to 3.0 upgrade guide; the operator is the only user.
- A short workflow audit comes first in the next phase, outside this sprint, so a skill update does not take weeks.
- 12-14 test policy after the tag: affected tests per change, and a nightly full run.

## Post-tag queue (one list, by owner)

None of these is started.
Each needs its own plan and grant under the new sprint's process.

### Adapter (040540, 041006)

1. Git hook timing, the RC 2 red: time the pre-child, `Popen` and child phases of a seated commit check under load, budgets unchanged; decide whether the hook needs a bound on `Popen`; make `test_git_stub_reaches_launcher` independent of host speed.
2. Codex `write_stdin`: the fork patch so a command sent through `write_stdin` reaches the hook.
3. Hooks run with `-B`: no bytecode written into the plugin tree.
4. `procStart` record: one record of the Linux tick form and the macOS form that `window.py` reads, with a test per host.
5. Interpreter notes in docs (README plugin-update note; handoff-templates kit-interpreter note).
6. Shape item 12 (a clicked approval) is unknown at Claude Code 2.1.347; prove it in the first run with a clicked approval.

### Tests (040550, 040709, 041008)

1. Mac evaluator order checks compare Claude Code tool-call times; census every `after < row at` check and judge by product results or product-side order. Plan after Kit P11's words are settled.
2. Agent reads after erratum 12 r4: decide between more harness observation and more sheet-block credit; prove with a fresh Linux and Mac walk.
3. The B16 collector bind miss.
4. Shape item 12 needs one walk with a deliberate approval (joint with Adapter item 6).
5. Fix 3 note: `echo ''` after a product command fails closed as short output.
6. The nightly full run and the per-change affected-test rule, as one plan.
7. The LinuxLeg guard: `LinuxLeg.test_linux_only_failure_fails_whole_check` fails on a Linux host instead of declaring its Mac host.

### Kit (040603, 040701, 040729, 041028)

- P1: `generate-plugins --check` under umask 077 (normalize generated modes to 0644 and 0755).
- P2: replace exact-sentence checks (fold with P10).
- P3 and P4: default-on bridge design and the Console launch-page message (joint with Console).
- P5: arrival sender form (`<NAME>-team.implementer@<NAME>` versus the notice form); joint with Adapter if the notice changes.
- P7: README line 136 — Codex is now tested on Linux and macOS.
- P9: Claude Code model-chooser notice (no sheet line proposed).
- P10: one completion sentence that both Claude Code and Codex meet.
- P11: sheet line 495 — "After it exits 0, run the command on its fourth line." Words first, then Tests item 1.

### Engine (final SITREP by hand, daemon already stopped)

The Engine Planner's close SITREP could not file (E-DAEMON-DOWN at about 04:12).
Its lint-clean draft is `.relays/v3/.engine/drafts/v3-engine.planner/SITREP-pair-planner-sprint-close-final.md`; root records its items here and did not restart the daemon.

1. E-1: start and stop budgets under load. The 2 s owner start budget can refuse a healthy start on a loaded host; the stop work deadline is 3.0 s; also the 10 s relay-client "unexpected error" timeout. Evidence `evidence/v3/engine-impl/owner-start-notifier-budget-repro-512a7c33-1`.
2. E-2: two wait-return reads have no elapsed check: `test_foreign_delivery.py` about line 808 and `test_api_service.py` about line 1766; each needs a `wait_until` or a wait-ceiling listing.
3. E-3: the Engine test-time note for the post-tag test policy.
4. E-4: name the Engine stress and long tests for the qualification group, with Tests.
5. E-5 (polish): a "held until <time>" status line when a delivery interval holds a ring.
6. E-6: Engine 113438 says a held verification is raised 900 s after R5; after PR 202 it is raised at the first poll, within about 60 s. Correct any page or walk step that copied the 900 s.

### Platform (040556, 041042)

- The operator-act approval popup with Touch ID and passkeys (root 135851), with Console, Authority and Store.

### Console (041113)

1. Polish list: `adt console open` refuses with no reason; the sheet does not say how to reach the page later; Settings must show the delivery interval as 0.
2. Polish-pass task note when the polish pass opens.
3. Affected-tests path map for the page readers (search by base name and by folder; open every hit).
4. The page side of Platform's approval popup.
5. For the record: the page can take about 24 s to settle on a slow engine; first cause to check if a page check times out.

## Remaining v3 work beyond the alpha

The rest of the 3.0 scope is planned, designed or documented in this sprint folder: `ROADMAP.md`, `RECONCILE.md`, the per-lane `HANDOFF-*.md` files, `plans/` and `designs/`.
The next sprint re-censuses it against `ab8abd61` before routing.

## Evidence to keep

Paths under `evidence/v3/` and `worktrees/` are on the main Mac.

Delete nothing until each owner releases it.

- `evidence/v3/vm-walk/walk-081324`: result-B20 to result-B23, both shape-verdict files, the B21 and B22 projections, the probe folders, the B41 to B44 packages.
- The VM base image and the stopped copies B22 and B23: private, 0700, main Mac only; Tests asks to keep B22 and B23 until its items 1 and 2 land.
- `evidence/v3/collect3-014720`, `collect4-025225`, `rc-ab8abd61-032312`, `c16-163052`, `kit-warning-083850`, `kit-sheet-213318`, `console-054727`.
- `worktrees/v3-console-054727`.
- Engine: the stop-race evidence (manifest `40011fe3`, relay 235301), the leg A failure evidence (232907), the Engine stop-wakes plan files, and the worktrees `worktrees/v3-engine-stop-233620` and `v3-engine-ceilings-000356` until the Engine Implementer releases them.
- On the Linux build server: the work folders `linux-03c707ce55` and `rcyny27i_2`.
- The untracked plan, evidence and relay files in this sprint folder.

## Environment notes for the next sprint

- This Mac still has 2.9.7: the `agentic-dev-team-skills` marketplace (GitHub `main`) and the `adt-pair`, `adt-orchestrator` and `adt-master` plugins at 2.9.7.
  Remove them before the alpha install from `llms-install.md`, which assumes a fresh account.
- Several seats showed `identity=mismatch` (client `2.9.7@22f57b68`, daemon `2.9.7@729bbcbe`) since 12-17 12:39; delivery worked; irrelevant once 2.9.7 is removed.
- The main checkout has an uncommitted change in `tools/relay_engine/reconcile.py` from before this session; nobody in this sprint owns it; read it before discarding it.
- On this Mac the `adt` link in the user bin folder is absent and the kit clone folder does not exist.

## Input for the workflow audit

What made the last two weeks slow, as root saw it:

1. A Mac walk evaluator that credited only exact shapes of the agent's own commands; each new agent habit cost a fix, a landing and a new VM run (four collector fixes in two days).
2. Full product ceremony (plan, several review rounds, two-host gate, PR, publication grant, gate review, landing grant, readback) applied to test tooling.
3. Serial scheduling where legs could run in parallel (RC after walks, walks after landings).
4. Idle gaps where the last read went TO root and no one told the builder to start (12-17: 2 h 13 min).
5. Many crossed relays and re-rulings between Planner, Reviewer and root on the same point.
6. External limits: the 8 h guest sign-in, SSH re-approval to the build server, host load during RC.
