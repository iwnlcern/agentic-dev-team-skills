# Testing practice

This file is the one home of the kit's test practice (DD-v3-tests § 3.1); other documents point here instead of restating it.

## Everyday

Run every test through a guarded runner on every host.
Use `release-check.py batch` for a batch stage and `release-check.py full` for a full leg.
For a bounded run on debianHome, the main Mac or the Mac mini, use `python3 -B tools/release-check.py guarded --out DIR -- COMMAND...`.
On debianHome, invoke the wrapper through `remote-run` so the metadata comes from the account that runs the tests.
Choose a new evidence directory outside the approval-seal folder.
The runner records metadata only before and after the tests, never opens files in the seal folder and never lists `keys`.
A metadata difference stops the run after the last test step.
The guard detects changes and does not isolate test children from the account's folder.

Run the test modules for what you changed, and check the trap list below for tests that read your paths from elsewhere.
When you are unsure which modules apply, run the whole engine suite.
A plan's verification lines name test modules, never the whole suite.
No test session runs over 30 minutes (R265).
Every check names the decision its result can change, or it does not run (R250.5).
No test asserts a wall-clock duration as pass or fail.
Run batch and helper scripts under Bash, or avoid naming any variable `path`, `status`, `argv` or `pipestatus`, which zsh uses for its own state.
A test that starts a long-lived child (a daemon, a server, a watcher) passes it the inherited environment, because the release check finds a step's leftover descendants by an environment marker (`ADT_RELEASE_STEP`) or by the step's process group; a child started in a new session with an environment built from scratch escapes that sweep.
On macOS the sweep cannot see the environment of platform binaries (`/bin`, `/usr/bin` and the other system directories), so a detached shell or system tool cannot be attributed to its step.
The mac leg lists such processes that started during the leg with a working directory in the repository or the leg's output directory as `unattributed` in `results.json`, and never kills them; the linux leg stops them like any other leftover.
A test that detaches such a child stops it itself.

Run one engine module from the repository root, with the results environment the engine tests require (`test_e2e_chain` skips its census test without it).
Replace `<run>` with a unique name for a new evidence directory in the guarded commands below.

    PYTHONPATH=tools PYTHONWARNINGS=error::ResourceWarning RELAY_ENGINE_RESULTS_ROOT="$(mktemp -d "$HOME/.cache/relay-engine-results.XXXXXX")" RELAY_ENGINE_MATRIX_RUN="$(python3 -B -c 'import uuid; print(uuid.uuid4())')" python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-engine-proof-<run>" -- python3 -B -m unittest relay_engine.tests.<module>

Check out under umask 022 to preserve the tracked file modes Git records, because `generate-plugins.py --check` and `check-generate-plugins.py` refuse mode drift.
Use `-B` to prevent the test commands from writing bytecode caches.
The flag does not prevent Python from reading a cache.
The ordinary checkout guard refuses untracked or ignored bytecode to keep it out of the test inputs.

The summary must read `OK` with no `skipped=` count; the release check fails a module that skips a test or runs none.
The release check runs `relay_engine.tests.test_act_hook_binding` only on Linux because the test requires a store-free account.
On a Linux host, also set `RELAY_ENGINE_ACL_DIR` to a folder on a file system that accepts a default ACL (the release image uses `/var/tmp`); the ACL tests fail, never skip, without it.

The engine suite's `test_api_schema` compiles the generated Rust and TypeScript bindings, so it needs three pinned toolchains: rustc, node, and TypeScript with its native package for the platform.
It looks for them under `$ADT_TOOLCHAINS`, else `~/.local/share/adt-toolchains`, at `rust-1.99.1/bin/rustc`, `node-v26.13.0/bin/node` and `typescript-7.0.2/node_modules/typescript/bin/tsc`, with the native package at `typescript-7.0.2/node_modules/@typescript/typescript-<platform>`.
It checks each version exactly: rustc and node by their whole banners, so a rustc build whose banner is not `rustc 1.99.1 (58cf8f9c3 2026-10-13)` fails, and tsc by its `Version` line.
The test never names the native package, so a missing one shows as tsc failing, not as a missing file.
`$ADT_TOOLCHAINS` replaces the default folder rather than adding to it, and an empty value resolves to the current directory.
Without the toolchains `test_api_schema` fails or errors; no other test module needs them.
The linux leg installs the same versions, with pinned digests, in its image (`tools/release-check.Dockerfile`), so only the mac leg and a contributor's machine need a local install.
The Linux image also carries Playwright and playwright-core 1.62.1 and Chromium headless shell 151.0.7922.34 (revision 1234) at `/opt/adt-toolchains/page-toolchain-1.62.1`, with npm tarballs checked against their SHA-512 integrity values and browser archives pinned by architecture to SHA-256 values measured for this image.
After any change to the API registry, its definitions or `tools/generate-api.py` itself, run `python3 -B tools/generate-api.py --write` first and `python3 -B tools/generate-plugins.py` second, because the plugin generator copies the four generated API files into `plugins/`; in the other order the plugin copies stay stale and `generate-plugins.py --check` fails.
`python3 -B tools/generate-api.py --check` verifies the generated files without writing them.

Run the release runner's own tests (they need Docker):

    PYTHONPATH=tools python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-runner-proof-<run>" -- python3 -B -m unittest discover -s tools/release_check_tests -v

## Ordinary batch driver

On debianHome, run the changed test modules, every test module that imports a changed module, and every trap-list target for a changed path, leaving out the modules the release check excludes.
Always run every whole-tree scanner, including the census, registry and inventory tests and both generator checks, regardless of what the importer selection picks.
If changed paths cannot be mapped with certainty, run the whole kept roster once on debianHome and record why in the batch note.
On the main Mac, run only the named macOS witnesses, such as the Adapter shell suite and launch or host-environment checks that Linux cannot cover.
Both full legs run only at the first combined integration of the remaining stages and at the alpha release candidate.
Those milestones use `release-check.py full` with its existing verdict rules.

Attribute a red to the code site its failure names, not the failing test's file.
When the site is in one member's code, remove that member and have the Tests Planner reissue the note and rerun the rest from the top under the rerun grant.
A red that names no member's code, or a listed test failing at its recorded signature, goes to Quarantine and does not stop the batch once classified.
When the site cannot be named, stop and report to the Tests Planner and root.
Nothing is rerun past a red.

For a stage specified by an admitted batch, invoke `python3 -B tools/release-check.py batch STAGE --file MANIFEST.json --out OUT` from its dedicated linked worktree.
Use the same manifest and evidence path for every stage, and keep `OUT` under the operator's home and outside the worktree.
The staged driver orders `assembly`, `admission`, `mac`, `entry` and `full`, but the ordinary cadence does not call for a Docker entry pass or the full legs.
Admission finds Claude Code using the caller's `CLAUDE_BIN` or `PATH` and records the resolved executable for subsequent stages.
For macOS discovery witnesses and for single-module entry runs when the stage is invoked, require a clean final unittest status on stderr, with at least one test and no skips or expected failures.
Reuse a debianHome result in place of repeating the whole engine roster on debianHome before the Mac claim only when its tree is exactly the batch tip's tree and its environment, image, selector and outcome all match.
If an interrupt or low disk space stops `full`, the driver gives the full runner time to stop its own steps and labelled container before escalating.
The separate `native` stage needs the sealed assembly and a grant for the configured host.
Run staged `report` only when all six stage receipts exist and pass, not for ordinary batches that omit stages.
The operator claims and releases test hosts through the existing relay process, outside this command.
A failed stage is sealed as stopped and is never overwritten or accepted as input.

The JSON file names the full base OID, members in replay order, each predicted replay tree, selectors, native base evidence, and immutable local image ID.
For example, the object shape is:

```json
{
  "base": "<40-hex base commit>",
  "members": [{"name": "member-label", "donor": "<40-hex donor commit>", "tree": "<40-hex replay tree>"}],
  "entry_modules": {"relay_engine.tests.test_addresses": ["member-label"]},
  "kit_modules": ["test_kit_b_rulebook"],
  "native_base": "/absolute/path/to/sealed/native-base",
  "native": {"host": "debianHome", "expected": {"os": "Linux debian 13 x86_64", "python": "3.13.5", "git": "git version 2.47.3", "uid": 1000}},
  "image": "sha256:<64-hex local image ID>",
  "differences": {}
}
```

Omit unchanged differences.
The options are `adapter_shell` (default true), `mac_generator_fixture` (default false unless a generator script changed), `workers` (4), `cap_seconds` (1500), `removed_steps`, `native_added_steps`, and `full_added_steps`.
The three difference lists default to empty.
Native list entries are group/module names, such as `engine/test_retired`.
Full list entries are the existing full check's step IDs, such as `relay_engine.tests.test_new`.
The full stage invokes the existing ordinary full check without changing its step table, exclusions, or verdict rules.
A batch report is ordinary integration evidence, not a release verdict.

### Native cadence stages

Use the native stages for a batch note that names `debianhome` and `mac-witness`.
Use a clean Git checkout of the exact tip and set umask 022 before making the checkout.
Do not mark files assume-unchanged or skip-worktree.
Use a checkout with no untracked or ignored modules under `tools/`.
The manifest uses this shape:

```json
{
  "tip": "<40-hex tip>",
  "linux": ["relay_engine.tests.test_addresses"],
  "mac": ["test-adapter.sh", {"selector": "tools.release_check_tests.test_batch", "python": "/absolute/path/to/python3"}]
}
```

Set `linux` to `"kept"` to run the whole kept Linux roster.
The Linux stage adds its census, registry, inventory, and generator checks to either selection.
The Mac stage runs only the named witnesses.
Use an absolute interpreter path for a witness that requires a specific Python.

On debianHome, set `RELAY_ENGINE_ACL_DIR` to an owned directory with working default ACLs.
Keep the checkout and output under `~/remote-work/` on debianHome.
Run from the checkout on each host:

```sh
python3 -B tools/release-check.py batch debianhome --seat SEAT --file MANIFEST.json --out LINUX_OUT
python3 -B tools/release-check.py batch mac-witness --seat SEAT --file MANIFEST.json --out MAC_OUT --linux-evidence COPIED_DEBIANHOME_DIR
```

Copy the complete sealed `LINUX_OUT/debianhome` directory to the Mac and use its local path for `--linux-evidence`.
The Mac stage checks the seal and manifest and reads the upstream stage status.
It does not interpret another stage's step logs.
Each step retains its command, output, exit code, and timed stderr lines.
The Mac stage records sleep and wake in the power log.
If a step raised a stop, a later power fault does not change the stop.
The power receipt records the separate fault.
Inspect `stage.json` for the final result and stop kind.
Send a verified red to the existing batch classification process.

#### Host claims

Keep using WIDE QUIET to request a slot.
Use the holder's seat for `--seat`.
The native driver waits for the host lock before it runs preflight or starts a step.
An interrupt during that wait does not acquire a claim.
Do not remove the lock file.

The host writes `claims.jsonl` under `~/remote-work/host-claims/` on debianHome or `~/.adt-evidence/v3/host-claims/` on macOS.
Each claim has one row with its ID, seat, tip, stage, plan hash, output path, start, end, and exit.
The driver appends the complete row with a newline and syncs it to disk.
Steps do not inherit the lock.
The checkout guard refuses untracked or ignored modules and packages that the checkout root could supply to a step.
The checkout root stays on the import path for the tracked `tools` namespace.
The checkout guard rejects every untracked or ignored `.pyc` in the checkout, including files in `__pycache__`.
From the checkout root, remove untracked bytecode in caches or under `tools/` with `git ls-files --others -z -- ':(top,glob)**/__pycache__/*.pyc' ':(top,glob)tools/**/*.pyc' | xargs -0 rm -f --`.
The guard also rejects untracked or ignored links to package directories under `tools/`.
The driver records a dedicated group leader in `active.json` before it releases the step to run.
The group leader stays alive after the workload exits so a later driver can identify the group.
The driver stops the group and checks that no live member remains before it continues.
The step's `group.json` records each live leftover member's PID and command before cleanup.
The stage lists steps with leftovers, even when they pass.
A process that leaves the step session with `setsid` escapes group cleanup.
If that process keeps stderr open, the step stops as incomplete unless its unittest receipt proves a verified red.
The step receipt records held stderr beside the verified red when both occur.
A root folder without `__init__` can still satisfy an optional namespace import.
Compare the row's tip, stage, and plan hash with the sealed `stage.json` under the recorded output path.
The stage receipt has its own start and end, plus its status and any stop.
The claim row separately records the seat and the process exit.

If the driver dies, the operating system releases its lock.
Leave a valid `active.json` for the next driver to reconcile under the lock.
The next driver stops any recorded live step group before admitting a new claim.
The driver checks the leader's start time in UTC and its claim token before it signals a recovered group.
If the inventory fails or the recorded leader does not match, the driver refuses the claim without sending another signal.
A pre-`4cf9bfef` record can fail recovery on locale or time zone, which the `leader_start` format and local and UTC `ps` output can help identify.
Under the existing host lock, inspect that group with `ps` in the record's original time zone and locale.
Stop the group only if you verify ownership, or wait for it to exit before you retry the claim.
For a persistent refusal, acquire the existing host lock before inspecting the recorded group.
Read the recorded group ID, leader start time, and token from `active.json`.
Compare them with an independent process listing.
Stop only a workload whose ownership you can verify.
If ownership remains uncertain, leave the group untouched and wait for it to exit.
Leave the claim record for the next driver after you check that no live member remains.
If `active.json` lacks an end, the driver records the prior row with null end and exit.
The driver adds the prior ID to the new row's `previous_missing_end` field.
If the log already contains the active row at its tail, the driver does not append it again.

If the last log row is damaged, stop new claims on the host.
Acquire the existing lock before repairing the ledger.
Save copies of `claims.jsonl` and `active.json` before changing either file.
Remove only the damaged last row if a valid `active.json` can supply it.
Leave `active.json` for the driver to recover the row on its next claim.
If there is no valid recovery record, report the missing evidence before resuming claims.

Keep WIDE START and WIDE END until the harness lands and a real batch uses it successfully on both hosts.
After that, the claim log replaces WIDE START and WIDE END for native harness runs only.
Runs outside the harness still use both relays.

## Quarantine

Each batch note and builder reads this list at the tip.
Each entry records the unittest ID, the failure's signature line, the date added, and the relay or plan that owns the fix.
The list holds at most five entries.
A sixth finding that would enter Quarantine stops the batch for the Tests Planner and root to resolve.
Remove an entry in the commit that lands its fix and run the whole test module in that commit's verification.
A quarantined test still runs and its result is reported alongside the batch's other results.
Quarantine only changes whether the recorded failure blocks the batch.
Classify each FAIL or ERROR block in the unittest output on its own; one test can print several blocks, one for each failing subtest and one for each error in setup or cleanup.
A block's unittest ID is the dotted name in parentheses on its header line; subtest parameters after it do not change the ID.
A block's exception line is the first line after its Traceback (most recent call last): line that does not start with a space; every frame line, the File line, its source line and any ^ or ~ marker line, starts with a space, and later message lines and notes are not part of it.
An entry matches a block only when the block's header line starts with FAIL:, the first line after the block's dashed separator line starts with Traceback (most recent call last): and no later line in the block starts with it, the block's unittest ID is the entry's, its exception line starts with AssertionError:, and a regular-expression search of the entry's signature finds a match in that line.
Every block that no entry matches is red.
A test that runs on one host by design and skips elsewhere by its own guard is not a quarantine entry.
Run it on its designated host at the milestone full runs, and name it as a batch witness on that host when a member's changed paths reach it.

| Unittest ID | Failure signature | Date added | Owner item |
| --- | --- | --- | --- |
| `relay_engine.tests.test_parity.TestParity.test_native_blocked_script_leg_matches_frozen_golden` | `^AssertionError: \{'single': \{'tools/relay-engine-fixtures/.* != \{'file_root': \{'tools/relay-lint-fixtures/` | 2026-12-07 | Platform stage 4 step 5, named in `v3-platform/SITREP-pair-planner-20261207-045512.md` |
| `relay_engine.tests.test_operator_daemon_join.OperatorDaemonJoinTests.test_installed_first_read_eof_after_foreground_loss` | ` : timed out waiting for the custodian to park before first claim$` | 2026-12-08 | Platform, `v3-platform/SITREP-pair-planner-20261207-223731.md` |
| `relay_engine.tests.test_operator_daemon_join.OperatorDaemonJoinTests.test_installed_cli_delivers_and_reaps_held_notifier_on_term` | ` : timed out waiting for the custodian to park at final check$` | 2026-12-08 | Platform, `v3-platform/SITREP-pair-planner-20261207-223731.md` |
| `relay_engine.tests.test_operator_daemon_join.OperatorDaemonJoinTests.test_installed_cli_delivers_and_reaps_held_notifier_on_term` | `^AssertionError: host delay: notifier program start after submit \(held\) not reached after [0-9]+\.[0-9] s \(ceiling 20 s\)$` | 2026-12-08 | Platform, `v3-platform/SITREP-pair-planner-20261207-223731.md` |

## The release check

The check never builds or pulls the release image.
It resolves the local tag, then starts each Linux container by the resolved immutable image ID with `--pull=never`.
Use `full --image sha256:<64 lowercase hex digits>` to require the same ID on the host Linux leg and in the macOS leg's Docker tests.
If the tag does not resolve on the native platform, or it resolves to a different ID than the pin, the Linux leg stops at setup and the macOS `release_check_tests` step fails at class setup.
Use `python3 -B tools/release-check.py image show` to see the lookup record.

A separately authorized image build uses `python3 -B tools/release-check.py image build --operator-verified-absent --out DIR`, where `DIR` is a new directory under `$HOME`.
Verify the tag's absence on the live image store before using the flag.
The command refuses a resolving tag and keeps the verification statement and lookup in `before.json` before it starts the write, then records the outcome in `after.json`.
If an idle Docker client hides an existing image and the caller confirms absence, the build can replace the image behind that tag.

Use the release check at the first combined integration of the remaining stages and at the alpha release candidate:

    python3 -B tools/release-check.py full --out <a directory under $HOME>

It runs every step on two legs side by side: `mac` on this host and `linux` in a Docker container built from `tools/release-check.Dockerfile` (Python 3.11, linux/aarch64 on this machine).
Each leg is cut at 30 minutes, and anything unfinished at the cap counts as failed.
A failure on either leg fails the check, and the runner never turns a failure green.
The results go to `<out>/release-check.json`, with one `results.json` per leg; `--out` must be under `$HOME`, since macOS purges `/tmp` and `/var/folders`.
At the release head, add `--release`, which requires both legs, a cap of at most 1800 seconds per leg, and an exact match to the reviewed exclusion paths, reasons and omitted steps.
A mismatch or uncovered discovered unit stops the run before either leg starts.
The release summary records `release`, `cap_seconds`, the legs run and the validated literal exclusions also written to the Linux plan and both leg results.
Every `test_*.py` under `tools/` is a discovered unit, so a new test module or directory refuses the start until a step runs it or the exclusion table names it.

### After a SIGKILL

An interrupt (Ctrl-C, SIGTERM, SIGHUP) stops every step and the container and writes results, but a SIGKILL of the runner itself cannot run that stop path: its running steps and its linux container keep running, and no `release-check.json` or `results.json` is written.
Two files exist from the start: `linux/container.json` holds the run's container label, and each leg's `started.jsonl` holds one line per started step (`id`, `pid`, `marker`).
List what the killed run left (set `OUT` first):

    OUT=<the run's --out directory>
    docker ps -q --filter "label=$(python3 -B -c 'import json, sys; print(json.load(open(sys.argv[1]))["label"])' "$OUT/linux/container.json")"
    python3 -B -c 'import json, sys; [print(row["pid"], row["marker"]) for row in map(json.loads, open(sys.argv[1]))]' "$OUT/mac/started.jsonl"

Stop each listed container with `docker stop <id>`.
For each `<pid> <marker>` line, check the group still runs that step (`ps -o pid,pgid,command -g <pid>`), stop it with `kill -TERM -- -<pid>`, which also reaches its members whose environment macOS hides, then stop by pid anything still carrying the marker, as listed by `ps -E -ww -o pid=,command= -U "$(id -u)" | grep -F "ADT_RELEASE_STEP=<marker>"`.

## Trap list

Each line names changed paths whose dependent tests live elsewhere, so a run of only the obvious modules would miss them.
Every row uses one rule: a test module or check is listed when its own code reads the row's path, or when it imports a helper or loads a script whose code it uses does; modules the release check excludes are left out.
The rows were measured on the tree against the v3 test audit's reverse map.

- `skills/**`, `shared/**`, `vendor/**`, `LICENSE*`, `tools/generate-plugins.py` → `test_e2e_chain`, `test_cold_install`, `test_version`, `check-generate-plugins.py`, `generate-plugins.py`, `tools/kit_tests`
- `plugins/**` → `test_version`, `test_e2e_chain`, `check-generate-plugins.py`, `generate-plugins.py`, `tools/kit_tests`
- `tools/relay_engine/*.py` → `test_version`, `test_e2e_chain`, `test_cold_install`, `test_relay_monitor`, `test-adapter.sh`, `check-generate-plugins.py`, `generate-plugins.py`, `tools/kit_tests`
- `tools/relay` → `check-generate-plugins.py`, `test-adapter.sh`, `test_relay_monitor`, `tools/kit_tests`
- `tools/**` → `check-generate-plugins.py`, `test_identity_matrix`, `test_version`
- `tools/adapters/**` → `test-adapter.sh`, `check-generate-plugins.py`, `generate-plugins.py`, `tools/kit_tests`
- `tools/relay_engine/errors.py`, `tools/relay_engine/strings.py` → `test_errors`, `test_strings_gate`, `test_api_registry`
- `tools/relay-lint.py` → `check-fixture-readme-census.py`, `check-generate-plugins.py`, `check-relay-lint-fixtures.py`, `check-timestamp-drift.py`, `test-adapter.sh`, `test_authority`, `test_authority_fold10`, `test_authority_fold11`, `test_authority_fold12`, `test_cold_install`, `test_draft_shape`, `test_draft_shape_lint`, `test_e2e_chain`, `test_finding_tags`, `test_fixture_seam_copy`, `test_fold_contract`, `test_history_audit`, `test_judging`, `test_lint_relay_root_record`, `test_merge_claim`, `test_parity`, `test_plan_shape_warnings`, `test_root_lint_corrections`, `test_routed_notice`, `test_show_diagnostics`, `test_version`
- `tools/relay-lint-fixtures/**` → `check-fixture-readme-census.py`, `check-generate-plugins.py`, `check-relay-lint-fixtures.py`, `test-adapter.sh`, `test_cold_install`, `test_draft_shape`, `test_draft_shape_lint`, `test_e2e_chain`, `test_finding_tags`, `test_fixture_seam_copy`, `test_fold_contract`, `test_history_audit`, `test_human_gate`, `test_judging`, `test_judging_agreement`, `test_lint_relay_root_record`, `test_merge_claim`, `test_parity`, `test_root_lint_corrections`, `test_routed_notice`, `test_show_diagnostics`, `test_version`
- `tools/relay-engine-fixtures/**` → `test_bootstrap_tools`, `test_draft_shape`, `test_draft_shape_admission`, `test_draft_shape_lint`, `test_finding_tags`, `test_fixture_seam_copy`, `test_fold_contract`, `test_history_audit`, `test_human_gate`, `test_jcs`, `test_judging`, `test_judging_agreement`, `test_lint_relay_root_record`, `test_merge_claim`, `test_migrate`, `test_parity`, `test_plan_contract`, `test_plan_shape_warnings`, `test_projections`, `test_root_lint_corrections`, `test_routed_notice`, `test_show_diagnostics`
- `tools/check-relay-lint-fixtures.py` → `check-fixture-readme-census.py`, `check-generate-plugins.py`, `test_fixture_seam_copy`, `test_version`
- `tools/measure-plan-shape.py` → `test_plan_shape_warnings`
- `README.md`, `CHANGELOG.md`, `tools/TESTING.md`, `tools/check-generate-plugins.py` → `tools/kit_tests`

Notes on the entries:

- A new or removed engine module also changes the engine roster (`version.py` `ROSTER`) and `LOCKED_ENGINE_SET` in `check-generate-plugins.py`, which those tests compare.
- A new error code also joins `_CODE_VALUES` (`tools/relay_engine/strings.py`), the all-members list the string gate checks.
- A change to the legacy error registry (`errors.ERRORS`, `errors.ERROR_VARIANTS`, `errors.POLICY_CODES` or `strings._CODE_VALUES`) moves the digest that `test_api_registry`'s `test_legacy_registry_unchanged` pins, so the change updates that pin in the same commit.
- Engine modules and `tools/adapters/` ship into `plugins/` (`generate-plugins.py` `ENGINE_SET` and `TOOLS_SET`), so a change there also needs regenerated plugins and `generate-plugins.py --check`.
- The `tools/**` row names the modules that copy the whole `tools/` tree, so they are not repeated on the other rows.
- `test_cold_install` reads `skills/` through `ruled_manifest`, which it imports from `test_e2e_chain`, and `test_version` reads `skills/`, `shared/`, `vendor/` and `LICENSE*` through the generator's `generate_tree`.
- The `tools/relay-lint-fixtures/**` and `tools/relay-lint.py` entries last until those files are deleted (DD-v3-tests stage 4).
- The `tools/kit_tests` target is the Kit tests' directory, run as one command: `PYTHONPATH=tools python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-kit-proof-<run>" -- python3 -B -m unittest discover -s tools/kit_tests`.
