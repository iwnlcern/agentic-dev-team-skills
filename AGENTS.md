# AGENTS.md

Instructions for coding agents working on this repository.

## Repo map

- `skills/`, `shared/`, `tools/`, and `vendor/` are the hand-edited canonical sources.
  The exception is `shared/reference.md`, which the plugin generator writes from the engine's `relay reference` output.
- `plugins/` is generated output. Never hand-edit anything under `plugins/`; edit the canonical source and regenerate.
- `tools/` carries the linter, the generator, the relay engine, their fixture matrices, and host adapters (setup guide: `tools/adapters/README.md`).
- `docs/sprints/` holds working records (`active/` for running sprints, `archive/` for closed ones); a sprint's relay trees live under `.relays/` substrates that `.gitignore` excludes from tracking, and they are immutable history — never edit or delete a filed relay.

## Commands

- Regenerate plugin trees: `python3 tools/generate-plugins.py`
- Verify generated trees match canonical sources: `python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-plugins-check-<run>" -- python3 -B tools/generate-plugins.py --check`
- Self-tests: `python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-lint-fixtures-<run>" -- python3 -B tools/check-relay-lint-fixtures.py`, `python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-timestamp-check-<run>" -- python3 -B tools/check-timestamp-drift.py`, `python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-plugins-test-<run>" -- python3 -B tools/check-generate-plugins.py`, `python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-fixture-census-<run>" -- python3 -B tools/check-fixture-readme-census.py`, and `python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-adapter-test-<run>" -- bash tools/adapters/claude-code/test-adapter.sh`
- Engine test suite, contributor entry point (assumes a POSIX shell, `python3` at 3.11 or newer and Git 2.47 or newer on `PATH`, and for `test_api_schema` the pinned toolchains `tools/TESTING.md` names): `PYTHONPATH=tools PYTHONWARNINGS=error::ResourceWarning RELAY_ENGINE_RESULTS_ROOT="$(python3 -c 'import tempfile; print(tempfile.mkdtemp())')" RELAY_ENGINE_MATRIX_RUN="$(python3 -c 'import uuid; print(uuid.uuid4())')" python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-engine-test-<run>" -- python3 -B -m unittest discover -s tools/relay_engine/tests -t tools`
  Check out under umask 022 to preserve the tracked file modes Git records. The plugin checks refuse mode drift.
  Check that the unittest result summary shows `OK` and no skips. Diagnostic output may follow the summary.
  `TestCensus.test_census_artifact_schema` in `tools/relay_engine/tests/test_e2e_chain.py` checks the required results environment.
  The results environment uses an unretained directory under the system temp root. The run does not produce the engine lane's retained acceptance artifacts. See the engine plan for those steps.
  On a Linux host, also set `RELAY_ENGINE_ACL_DIR` to a folder on a file system that accepts a default ACL (the release image uses `/var/tmp`); the ACL tests fail, never skip, without it.
- Regenerate the API schema and bindings after any change to the API registry, its definitions or `tools/generate-api.py`, before regenerating plugin trees: `python3 tools/generate-api.py --write`
- Verify the generated API files match the registry: `python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-api-check-<run>" -- python3 -B tools/generate-api.py --check`
- Kit tests: `python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-kit-test-<run>" -- python3 -B -m unittest discover -s tools/kit_tests`
- Lint one relay: `python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-lint-<run>" -- python3 -B tools/relay-lint.py <file>`

## Rules

- Run `python3 tools/generate-plugins.py --check` after any edit to `skills/`, `shared/`, `tools/`, `vendor/`, or the generator; commit regenerated `plugins/` output together with its canonical change.
- Provenance for every generated file lives in `plugins/PROVENANCE.json`; some generated files carry a do-not-edit banner, but the absence of a banner never means a file is hand-editable — `--check` fails on any hand edit under `plugins/` either way.
- In long-form `.md` files, put each full sentence on its own line.
- Do not add nested `AGENTS.md` files; this file is the only one.
