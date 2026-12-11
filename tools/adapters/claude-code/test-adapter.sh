#!/usr/bin/env bash
set -u
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOLS_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
ROOT="$(cd "$TOOLS_DIR/.." && pwd)"
HOOK="$SCRIPT_DIR/relay-lint-posttooluse.sh"
BASH_GUARD="$SCRIPT_DIR/bash-relay-guard.sh"
SETTINGS="$SCRIPT_DIR/settings-snippet.json"
BASH_BIN="$(command -v bash)"
tmp="$(mktemp -d)"
cleanup() { rm -rf "$tmp"; }
trap cleanup EXIT
skills_root="$tmp/skills"
mkdir -p "$skills_root/tools"
# The hooks lint through tools/relay only (v3-design-amend-9): the fixture skills root carries the engine CLI.
cp "$TOOLS_DIR/relay" "$skills_root/tools/relay"
cp -R "$TOOLS_DIR/relay_engine" "$skills_root/tools/relay_engine"
mkdir -p "$tmp/work/.relays/run1" "$tmp/work/.relays/run2" "$tmp/work/src"
# Explicit-file lint is the authoring path: stamped, fresh filenames are the contract; tests author like agents author.
stamp="$(date +%Y%m%d-%H%M%S)"
clean_relay="$tmp/work/.relays/run1/clean-$stamp.md"
fd1_relay="$tmp/work/.relays/run1/dirty-fd1-$stamp.md"
e1_relay="$tmp/work/.relays/run1/dirty-e1-$stamp.md"
cp "$SCRIPT_DIR/fixtures/clean.md" "$clean_relay"
cp "$SCRIPT_DIR/fixtures/no-fold-scope.md" "$fd1_relay"
cp "$SCRIPT_DIR/fixtures/empty-final-status.md" "$e1_relay"
index_relay="$tmp/work/.relays/run1/INDEX.md"
raw_split_index="$tmp/work/.relays/run2/INDEX.md"
touch "$tmp/work/.relays/run1/.keep" "$index_relay" "$tmp/work/src/note.md"
run_hook() {
  local file="$1" skills="$2" home_dir="$3" path_value="$4"
  printf '{"tool_input":{"file_path":"%s"}}' "$file" | RELAY_LINT_SKILLS_ROOT="$skills" HOME="$home_dir" PATH="$path_value" "$BASH_BIN" "$HOOK" 2>"$tmp/stderr"
}
assert_case() {
  local name="$1" file="$2" skills="$3" home_dir="$4" path_value="$5" expected="$6" want="$7"
  run_hook "$file" "$skills" "$home_dir" "$path_value"
  local rc=$?
  if [ "$rc" -ne "$expected" ]; then
    echo "FAIL $name: expected exit $expected got $rc" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  if [ -n "$want" ] && ! grep -Fq "$want" "$tmp/stderr"; then
    echo "FAIL $name: expected stderr to contain: $want" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  if [ -z "$want" ] && [ -s "$tmp/stderr" ]; then
    echo "FAIL $name: expected silent stderr" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  echo "PASS $name"
}
assert_case_engine_json() {
  local name="$1" file="$2" skills="$3" home_dir="$4" path_value="$5" expected="$6"
  run_hook "$file" "$skills" "$home_dir" "$path_value"
  local rc=$?
  if [ "$rc" -ne "$expected" ]; then
    echo "FAIL $name: expected exit $expected got $rc" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  if ! grep -q '"errors"' "$tmp/stderr"; then
    echo "FAIL $name: expected engine JSON errors body" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  echo "PASS $name"
}
stage_engine_root() {
  local root="$1" generation="$2" launchers launcher
  launchers="$(PYTHONPATH="$TOOLS_DIR" python3 -c \
    'from relay_engine.version import ROSTER; print("\n".join(path for path in ROSTER if "/" not in path))')" || return 1
  rm -rf "$root/tools" || return 1
  mkdir -p "$root/tools" || return 1
  while IFS= read -r launcher; do
    cp -p "$TOOLS_DIR/$launcher" "$root/tools/$launcher" || return 1
  done <<< "$launchers"
  cp -R "$TOOLS_DIR/relay_engine" "$root/tools/relay_engine" || return 1
  # The trace is test-fixture instrumentation in a real roster member: the
  # hook still executes the bundled CLI and rules, while the selected cache
  # prefix becomes observable without replacing it with a mock.
  printf '%s\n' \
    'import os as _e3_os' \
    'if _e3_os.environ.get("ADT_E3_ENGINE_TRACE"):' \
    '    with open(_e3_os.environ["ADT_E3_ENGINE_TRACE"], "a", encoding="utf-8") as _e3_trace:' \
    "        _e3_trace.write(\"$generation\\n\")" \
    >> "$root/tools/relay_engine/__init__.py"
}
refresh_shared_root() (
  set -eu
  candidate_tools="$1"
  skills_root="$2"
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
expected_engine_fingerprint() {
  local tools_dir="$1"
  PYTHONPATH="$TOOLS_DIR" python3 -c \
    'from pathlib import Path; import sys; from relay_engine.version import fingerprint; print(fingerprint(Path(sys.argv[1])))' \
    "$tools_dir"
}
assert_relay_version() {
  local name="$1" relay="$2" install="$3" kit="$4" fingerprint="$5"
  local output rc
  output="$("$relay" version 2>"$tmp/stderr")"
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "FAIL $name: expected relay version exit 0, got $rc" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  if ! python3 -c '
import json
import os
import sys
actual = json.loads(sys.stdin.read())
expected = {"fingerprint": sys.argv[3], "install": os.path.realpath(sys.argv[1]), "kit": sys.argv[2]}
raise SystemExit(0 if actual == expected else 1)
' "$install" "$kit" "$fingerprint" <<<"$output"; then
    echo "FAIL $name: expected exact kit/fingerprint/install triad" >&2
    echo "expected install=$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$install") kit=$kit fingerprint=$fingerprint" >&2
    echo "actual $output" >&2
    return 1
  fi
  echo "PASS $name"
}
assert_case_engine_json_origin() {
  local name="$1" file="$2" skills="$3" home_dir="$4" path_value="$5" expected="$6" origin="$7"
  local trace="$tmp/e3-engine-trace"
  : > "$trace"
  printf '{"tool_input":{"file_path":"%s"}}' "$file" | ADT_E3_ENGINE_TRACE="$trace" RELAY_LINT_SKILLS_ROOT="$skills" HOME="$home_dir" PATH="$path_value" "$BASH_BIN" "$HOOK" 2>"$tmp/stderr"
  local rc=$?
  if [ "$rc" -ne "$expected" ]; then
    echo "FAIL $name: expected exit $expected got $rc" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  if ! grep -q '"errors"' "$tmp/stderr"; then
    echo "FAIL $name: expected engine JSON errors body" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  if [ "$(cat "$trace")" != "$origin" ]; then
    echo "FAIL $name: expected only configured prefix $origin, got $(tr '\n' ' ' < "$trace")" >&2
    return 1
  fi
  echo "PASS $name"
}
stage_unsearched_prefix_decoys() {
  local home_dir="$1"
  mkdir -p "$home_dir/.agents/skills/tools" "$home_dir/.codex/skills/tools"
  local prefix
  for prefix in "$home_dir/.agents/skills/tools" "$home_dir/.codex/skills/tools"; do
    printf '%s\n' '#!/bin/sh' 'echo DECOY-UNSEARCHED-PREFIX >&2' 'exit 1' \
      > "$prefix/relay-lint.py"
  done
}
run_bash_guard() {
  local command="$1" background="$2" event="$3" skills="$4" home_dir="$5" path_value="$6"
  python3 -c 'import json,sys; print(json.dumps({"hook_event_name":sys.argv[1],"tool_input":{"command":sys.argv[2],"run_in_background":sys.argv[3] == "true"}}))' \
    "$event" "$command" "$background" \
    | RELAY_LINT_SKILLS_ROOT="$skills" HOME="$home_dir" PATH="$path_value" "$BASH_BIN" "$BASH_GUARD" 2>"$tmp/stderr"
}
assert_guard_case() {
  local name="$1" command="$2" background="$3" event="$4" expected="$5" want="$6"
  shift 6
  run_bash_guard "$command" "$background" "$event" "$skills_root" "$tmp/home" "$PATH_NORMAL"
  local rc=$?
  if [ "$rc" -ne "$expected" ]; then
    echo "FAIL $name: expected exit $expected got $rc" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  if [ -n "$want" ] && ! grep -Fq "$want" "$tmp/stderr"; then
    echo "FAIL $name: expected stderr to contain: $want" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  if [ -z "$want" ] && [ -s "$tmp/stderr" ]; then
    echo "FAIL $name: expected silent stderr" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  local forbidden
  for forbidden in "$@"; do
    if grep -Fq "$forbidden" "$tmp/stderr"; then
      echo "FAIL $name: stderr must not contain: $forbidden" >&2
      cat "$tmp/stderr" >&2
      return 1
    fi
  done
  echo "PASS $name"
}
payload_for_file() {
  python3 -c 'import json,sys; print(json.dumps({"hook_event_name":"PostToolUse","tool_name":"Write","tool_input":{"file_path":sys.argv[1]}}))' "$1"
}
payload_for_command() {
  python3 -c 'import json,sys; print(json.dumps({"hook_event_name":"PostToolUse","tool_name":sys.argv[1],"tool_input":{"command":sys.argv[2],"run_in_background":False},"cwd":sys.argv[3]}))' "$2" "$1" "$3"
}
assert_payload_handler() {
  local name="$1" handler="$2" script="$3" payload="$4" expected_rc="$5" want="$6" spy_rc="$7" expected_count="$8" expected_line="$9"
  : > "$spy_log"
  printf '%s' "$payload" \
    | SPY_LOG="$spy_log" SPY_HANDLER="$handler" SPY_RC="$spy_rc" SPY_STDERR="SPY-LINT-FAIL" \
      RELAY_LINT_SKILLS_ROOT="$spy_skills" HOME="$tmp/home" PATH="$PATH_NORMAL" \
      "$BASH_BIN" "$script" 2>"$tmp/stderr"
  local rc=$?
  if [ "$rc" -ne "$expected_rc" ]; then
    echo "FAIL $name: expected exit $expected_rc got $rc" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  if [ -n "$want" ] && ! grep -Fq "$want" "$tmp/stderr"; then
    echo "FAIL $name: expected stderr to contain: $want" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  if [ -z "$want" ] && [ -s "$tmp/stderr" ]; then
    echo "FAIL $name: expected silent stderr" >&2
    cat "$tmp/stderr" >&2
    return 1
  fi
  local actual_count
  actual_count="$(wc -l < "$spy_log" | tr -d ' ')"
  if [ "$actual_count" -ne "$expected_count" ]; then
    echo "FAIL $name: expected $expected_count linter invocation(s), got $actual_count" >&2
    cat "$spy_log" >&2
    return 1
  fi
  if [ -n "$expected_line" ] && ! grep -Fxq "$expected_line" "$spy_log"; then
    echo "FAIL $name: expected exact linter invocation: $expected_line" >&2
    cat "$spy_log" >&2
    return 1
  fi
  echo "PASS $name"
}
fail=0
# B3: preserve the guard's destination classifications across lexer changes.
assert_guard_destinations() {
  local name="$1" command="$2" expected="$3" actual
  actual=$(printf '%s' "$command" | python3 "$ROOT/tools/adapters/claude-code/relay-guard-destinations.py" /review)
  if [ "$actual" != "$expected" ]; then
    echo "FAIL $name: destination list differs" >&2
    fail=1
  else
    echo "PASS $name"
  fi
}
assert_guard_destinations "b3-dup-no-file" 'cmd >&2' ''
assert_guard_destinations "b3-existing-non-fd-operand-limitation" 'cmd >& relay.md' ''
assert_guard_destinations "b3-adjacent-fd-relay-write" 'cmd 2>&1 > relay.md' '/review/relay.md'
assert_guard_destinations "b3-separated-number-relay-write" 'cmd 2 >&1 > relay.md' '/review/relay.md'
assert_guard_destinations "b3-background-relay-write" 'cmd > relay.md &' '/review/relay.md'
PATH_NORMAL="$PATH"
spy_skills="$tmp/spy-skills"
spy_log="$tmp/spy-invocations"
mkdir -p "$spy_skills/tools/relay_engine"
cat > "$spy_skills/tools/relay" <<'PY'
import os
import sys

args = sys.argv[1:]
if args[:1] == ["lint"]:
    args = args[1:]  # the hooks call `relay lint <file>`; the log keeps the linted operands
with open(os.environ["SPY_LOG"], "a", encoding="utf-8") as stream:
    stream.write("|".join((os.environ["SPY_HANDLER"], *args)) + "\n")
message = os.environ.get("SPY_STDERR", "")
if message:
    print(message, file=sys.stderr)
raise SystemExit(int(os.environ.get("SPY_RC", "0")))
PY

# v1-v5 name the visible-root recognition boundary (v3 stage A: an INDEX.md inside a relay root, v2 and v5,
# is routed out before any lint and exits 0 silently). Each shape is exercised
# through both adapter entry points so their routing cannot drift apart.
visible_relay="$tmp/work/master/relays/run1/v1-$stamp.md"
visible_index_root="$tmp/work/master/relays/INDEX.md"
visible_index_nested="$tmp/work/master/relays/run1/INDEX.md"
near_miss="$tmp/work/docs/relays-notes.md"
hidden_relay="$tmp/work/.relays/run1/v4-$stamp.md"
hidden_index="$tmp/work/.relays/run-v5/INDEX.md"
mkdir -p "$tmp/work/master/relays/run1" "$tmp/work/.relays/run-v5"

printf 'x\n' > "$visible_relay"
assert_case "v1-write-visible-relay-root" "$visible_relay" "$skills_root" "$tmp/home" "$PATH_NORMAL" 2 "FAILS lint" || fail=1
printf 'x\n' > "$visible_relay"
assert_guard_case "v1-bash-visible-relay-root" "printf x > $visible_relay" false PostToolUse 2 "FAILS lint" || fail=1

: > "$visible_index_root"
assert_case "v2-write-visible-index-direct-root" "$visible_index_root" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
: > "$visible_index_root"
assert_guard_case "v2-bash-visible-index-direct-root" "printf x > $visible_index_root" false PostToolUse 0 "" || fail=1
: > "$visible_index_nested"
assert_case "v2-write-visible-index-nested" "$visible_index_nested" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
: > "$visible_index_nested"
assert_guard_case "v2-bash-visible-index-nested" "printf x > $visible_index_nested" false PostToolUse 0 "" || fail=1

assert_case "v3-write-relays-near-miss" "$near_miss" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
assert_guard_case "v3-bash-relays-near-miss" "printf x > $near_miss" false PostToolUse 0 "" || fail=1

printf 'x\n' > "$hidden_relay"
assert_case "v4-write-hidden-relay-root" "$hidden_relay" "$skills_root" "$tmp/home" "$PATH_NORMAL" 2 "FAILS lint" || fail=1
printf 'x\n' > "$hidden_relay"
assert_guard_case "v4-bash-hidden-relay-root" "printf x > $hidden_relay" false PostToolUse 2 "FAILS lint" || fail=1

: > "$hidden_index"
assert_case "v5-write-hidden-index" "$hidden_index" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
: > "$hidden_index"
assert_guard_case "v5-bash-hidden-index" "printf x > $hidden_index" false PostToolUse 0 "" || fail=1

assert_case "a-clean-relay" "$clean_relay" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
assert_case "b-dirty-fd1" "$fd1_relay" "$skills_root" "$tmp/home" "$PATH_NORMAL" 2 "FAILS lint" || fail=1
assert_case "b2-dirty-e1-tripwire" "$e1_relay" "$skills_root" "$tmp/home" "$PATH_NORMAL" 2 "FINAL_GIT_STATUS_SHORT is empty" || fail=1
assert_case "c-non-relay-path" "$tmp/work/src/note.md" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
assert_case "c2-non-md-relay-root" "$tmp/work/.relays/run1/.keep" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1

# Engine-capable installs must choose the structured engine command ahead of
# the standalone compatibility linter; the fallback root intentionally lacks
# both engine artifacts.
engine_skills="$tmp/engine-skills"
mkdir -p "$engine_skills/tools"
cp "$TOOLS_DIR/relay" "$engine_skills/tools/relay"
cp -R "$TOOLS_DIR/relay_engine" "$engine_skills/tools/relay_engine"
engine_clean="$tmp/work/.relays/run1/engine-clean-$stamp.md"
engine_dirty="$tmp/work/.relays/run1/engine-dirty-$stamp.md"
cp "$SCRIPT_DIR/fixtures/clean.md" "$engine_clean"
cp "$SCRIPT_DIR/fixtures/no-fold-scope.md" "$engine_dirty"
assert_case_engine_json "engine-preferred-dirty" "$engine_dirty" "$engine_skills" "$tmp/home" "$PATH_NORMAL" 2 || fail=1
assert_case "engine-preferred-clean" "$engine_clean" "$engine_skills" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
# engine-absent-fallback retired (v3 stage A): with no engine CLI the hooks report UNLINTED (no-legacy-linter-fallback).
engine_draft="$tmp/work/.relays/x/.engine/drafts/seat/DIRTY.md"
mkdir -p "$(dirname "$engine_draft")"
cp "$SCRIPT_DIR/fixtures/no-fold-scope.md" "$engine_draft"
assert_case "engine-drafts-exempt" "$engine_draft" "$engine_skills" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1

# c3, i1-i3 (v3 stage A, v3-design-amend-9): the engine renders INDEX.md and the hooks never lint it, so an
# empty, valid, out-of-order or malformed INDEX passes silently; INDEX content is the engine's, not the hook's.
assert_case "c3-empty-index-md" "$index_relay" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
printf '%s\n' \
  '| time | phase | role | dispatch | parent | from | to | cc | status | file |' \
  '|---|---|---|---|---|---|---|---|---|---|' \
  '| 20260601-120000 | AUDIT | Planner | d-e5 | — | pair-1.planner | orchestrator | — | returned | AUDIT-planner-20260601-120000.md |' \
  > "$index_relay"
assert_case "i1-valid-index-md" "$index_relay" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
printf '%s\n' '| 20260601-110000 | AUDIT | Planner | d-e5 | — | pair-1.planner | orchestrator | — | returned | AUDIT-planner-20260601-110000.md |' >> "$index_relay"
assert_case "i2-decreasing-index-row" "$index_relay" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
printf '%s\n' \
  '| time | phase | role | dispatch | parent | from | to | cc | status | file |' \
  '|---|---|---|---|---|---|---|---|---|---|' \
  '| 20260601-120000 | AUDIT | Planner | d-e5 | — | pair-1.planner | orchestrator | — | returned | AUDIT-planner-20260601-120000.md |' \
  '| 20260601-130000 | AUDIT | Planner | d-e5 | — | pair-1.planner | orchestrator | — | returned | raw | split |' \
  > "$raw_split_index"
assert_case "i3-raw-split-index-row" "$raw_split_index" "$skills_root" "$tmp/home" "$PATH_NORMAL" 0 "" || fail=1
mkdir -p "$tmp/bin" "$tmp/empty-skills" "$tmp/empty-home"
ln -s "$(command -v python3)" "$tmp/bin/python3"
if PATH="$tmp/bin" command -v relay-lint >/dev/null 2>&1; then
  echo "FAIL d-no-linter: sanitized PATH unexpectedly has relay-lint" >&2
  fail=1
else
  assert_case "d-no-linter" "$clean_relay" "$tmp/empty-skills" "$tmp/empty-home" "$tmp/bin" 2 "UNLINTED" || fail=1
fi

# Broken linter should be attributed to linter execution, not relay lint failure.
broken_skills="$tmp/broken-skills"
mkdir -p "$broken_skills/tools/relay_engine"
printf 'definitely not python\n' > "$broken_skills/tools/relay"
assert_case "e-broken-linter" "$clean_relay" "$broken_skills" "$tmp/home" "$PATH_NORMAL" 2 "linter execution failed" || fail=1

g1_relay="$tmp/work/.relays/run1/g1-$stamp.md"
printf 'x\n' > "$g1_relay"
assert_guard_case "g1-literal-relay-redirect" "printf x > $g1_relay" false PostToolUse 2 "FAILS lint" || fail=1

g2_target="$tmp/work/src/x.md"
printf 'x\n' > "$g2_target"
assert_guard_case "g2-non-relay-redirect" "printf x > $g2_target" false PostToolUse 0 "" || fail=1

g3_index="$tmp/work/.relays/run1/INDEX.md"
printf '%s\n' \
  '| time | phase | role | dispatch | parent | from | to | cc | status | file |' \
  '|---|---|---|---|---|---|---|---|---|---|' \
  '| 20260601-130000 | AUDIT | Planner | d-g3 | — | pair-1.planner | orchestrator | — | returned | raw | split |' \
  > "$g3_index"
assert_guard_case "g3-index-heredoc-is-not-linted" "cat <<'EOF' > $g3_index" false PostToolUse 0 "" || fail=1

printf 'x\n' > "$tmp/work/a.md"
assert_guard_case "g4-mv-to-relay-directory-is-generic" "mv $tmp/work/a.md $tmp/work/.relays/run1/" false PostToolUse 2 "could not be linted" || fail=1

g5_relay="$tmp/work/.relays/run1/g5-$stamp.md"
printf 'x\n' > "$g5_relay"
assert_guard_case "g5-interpreter-one-liner-is-residual" "python3 -c \"open('$g5_relay','w')\"" false PostToolUse 0 "" || fail=1

g6_relay="$tmp/work/.relays/run1/g6-$stamp.md"
printf 'x\n' > "$g6_relay"
assert_guard_case "g6-background-write-is-generic" "printf x > $g6_relay" true PostToolUse 2 "backgrounded Bash command" "FAILS lint" || fail=1

g7_relay="$tmp/work/.relays/run1/g7-$stamp.md"
printf 'x\n' > "$g7_relay"
assert_guard_case "g7-write-then-false-failure-event" "printf x > $g7_relay; false" false PostToolUseFailure 2 "FAILS lint" || fail=1

g8_one="$tmp/work/.relays/run1/one-$stamp.md"
g8_two="$tmp/work/.relays/run1/two-$stamp.md"
printf 'x\n' > "$g8_one"
printf 'x\n' > "$g8_two"
printf 'x\n' > "$tmp/work/b.md"
assert_guard_case "g8-multiple-relay-targets-are-generic" "cp $tmp/work/a.md $g8_one; cp $tmp/work/b.md $g8_two" false PostToolUse 2 "could not be linted" "$(basename "$g8_one")" "$(basename "$g8_two")" "FAILS lint" || fail=1

g9_relay="$tmp/work/.relays/run1/NOTINDEX-$stamp.md"
cp "$SCRIPT_DIR/fixtures/clean.md" "$g9_relay"
assert_guard_case "g9-notindex-routes-explicit-file-mode" "printf x > $g9_relay" false PostToolUse 0 "" || fail=1

# g10-g18: destination-based narrowing (DD-v295-b2 component 14; RECONCILE R3.13; plan-2 P6).
assert_guard_case "g10-stderr-to-devnull-is-silent" "ls $tmp/work/.relays/run1 2>/dev/null" false PostToolUse 0 "" || fail=1
assert_guard_case "g11-quoted-path-with-gt-is-silent" "printf '%s' 'see .relays/run1/x.md > y'" false PostToolUse 0 "" || fail=1
g12_src="$tmp/work/.relays/run1/g12-$stamp.md"; printf 'x\n' > "$g12_src"
assert_guard_case "g12-copy-from-relay-source-to-tmp-is-silent" "cp $g12_src $tmp/work/out.md" false PostToolUse 0 "" || fail=1
assert_guard_case "g13-backgrounded-stderr-redirect-is-silent" "ls $tmp/work/.relays/run1 2>/dev/null" true PostToolUse 0 "" || fail=1
assert_guard_case "g14-descriptor-dup-is-silent" "cat $tmp/work/.relays/run1/INDEX.md 2>&1 | head -3" false PostToolUse 0 "" || fail=1
g15_relay="$tmp/work/.relays/run1/g15-$stamp.md"
assert_guard_case "g15-stderr-into-relay-target-fires" "printf warn 2> $g15_relay" false PostToolUse 2 "could not be linted" || fail=1
assert_guard_case "g16-plain-ls-control-stays-silent" "ls $tmp/work/.relays/run1" false PostToolUse 0 "" || fail=1
assert_guard_case "g17-quoted-word-starting-with-gt-is-silent" "printf '%s' '>$tmp/work/.relays/run1/quoted.md'" false PostToolUse 0 "" || fail=1
g18_relay="$tmp/work/.relays/run1/g18-$stamp.md"; printf 'x\n' > "$g18_relay"
assert_guard_case "g18-attached-redirect-lints-target" "printf x >$g18_relay" false PostToolUse 2 "FAILS lint" || fail=1
g19_a="$tmp/work/.relays/run1/g19a-$stamp.md"; g19_b="$tmp/work/.relays/run1/g19b-$stamp.md"; printf 'x\n' > "$g19_a"; printf 'x\n' > "$g19_b"
assert_guard_case "g19-multiline-cp-list-has-two-destinations" "cp $tmp/work/a.md $g19_a
cp $tmp/work/b.md $g19_b" false PostToolUse 2 "could not be linted" || fail=1
assert_guard_case "g20-comment-with-apparent-redirect-is-silent" "ls $tmp/work # > $tmp/work/.relays/run1/never.md" false PostToolUse 0 "" || fail=1
assert_guard_case "g21-quoted-semicolon-operand-is-not-a-separator" "printf '%s' 'a;b' > $tmp/work/out.md" false PostToolUse 0 "" || fail=1
g22_relay="$tmp/work/.relays/run1/g22-$stamp.md"; printf 'x\n' > "$g22_relay"
assert_guard_case "g22-redirect-adjacent-to-separator-lints-target" "printf x >$g22_relay;true" false PostToolUse 2 "FAILS lint" || fail=1
# g23-g25: here-document bodies are data, never destinations (DD-v295-b2 component 14: quoted text never fires; plan-28 D27-R1).
g23_relay="$tmp/work/.relays/run1/g23-$stamp.md"
assert_guard_case "g23-quoted-heredoc-body-redirect-is-not-a-destination" "cat > $tmp/work/out.md <<'EOF'
> $g23_relay
EOF" false PostToolUse 0 "" || fail=1
assert_guard_case "g24-patch-body-redirect-is-not-a-destination" "apply_patch <<'PATCH'
*** Begin Patch
*** Update File: $tmp/work/src/note.md
@@
+value > $g23_relay
*** End Patch
PATCH" false PostToolUse 0 "" || fail=1
g25_relay="$tmp/work/.relays/run1/g25-$stamp.md"; printf 'x\n' > "$g25_relay"
assert_guard_case "g25-real-redirect-outside-body-is-the-only-destination" "cat > $g25_relay <<EOF
> $g23_relay
EOF" false PostToolUse 2 "FAILS lint" "could not be linted" || fail=1
g26_relay="$tmp/work/.relays/run1/g26-$stamp.md"; printf 'x\n' > "$g26_relay"
assert_guard_case "g26-here-string-does-not-swallow-the-next-command" "cat <<< hello
printf x > $g26_relay" false PostToolUse 2 "FAILS lint" || fail=1
g27_relay="$tmp/work/.relays/run1/g27-$stamp.md"; printf 'x\n' > "$g27_relay"
assert_guard_case "g27-escaped-quote-delimiter-ends-the-body" "cat <<\"E\\\"OF\" > $tmp/work/out.md
> $g23_relay
E\"OF
printf x > $g27_relay" false PostToolUse 2 "FAILS lint" "could not be linted" || fail=1
g28_relay="$tmp/work/.relays/run1/g28-$stamp.md"; printf 'x\n' > "$g28_relay"
assert_guard_case "g28-literal-backslash-in-quoted-delimiter-is-kept" "cat <<\"E\\qOF\" > $tmp/work/out.md
> $g23_relay
E\\qOF
printf x > $g28_relay" false PostToolUse 2 "FAILS lint" "could not be linted" || fail=1
g29_relay="$tmp/work/.relays/run1/g29-$stamp.md"; printf 'x\n' > "$g29_relay"
assert_guard_case "g29-bare-continuation-in-delimiter-vanishes" "cat <<E\\
OF > $tmp/work/out.md
> $g23_relay
EOF
printf x > $g29_relay" false PostToolUse 2 "FAILS lint" "could not be linted" || fail=1
g30_relay="$tmp/work/.relays/run1/g30-$stamp.md"; printf 'x\n' > "$g30_relay"
assert_guard_case "g30-quoted-continuation-in-delimiter-vanishes" "cat <<\"E\\
OF\" > $tmp/work/out.md
> $g23_relay
EOF
printf x > $g30_relay" false PostToolUse 2 "FAILS lint" "could not be linted" || fail=1
g31_relay="$tmp/work/.relays/run1/g31-$stamp.md"; printf 'x\n' > "$g31_relay"
assert_guard_case "g31-ansi-c-quoted-delimiter-quotes-like-single" "cat <<\$'EOF' > $tmp/work/out.md
> $g23_relay
EOF
printf x > $g31_relay" false PostToolUse 2 "FAILS lint" "could not be linted" || fail=1
g32_relay="$tmp/work/.relays/run1/g32-$stamp.md"; printf 'x\n' > "$g32_relay"; g32_tab="$(printf '\t')"
assert_guard_case "g32-missing-terminator-fails-open-to-an-advisory" "cat <<\$'E\\tOF' > $tmp/work/out.md
> $g23_relay
E${g32_tab}OF
printf x > $g32_relay" false PostToolUse 2 "could not be parsed" || fail=1
g33_relay="$tmp/work/.relays/run1/g33-$stamp.md"; printf 'x\n' > "$g33_relay"
assert_guard_case "g33-uncertain-delimiter-with-unbalanced-body-quote-is-an-advisory" "cat <<\$'E\\tOF' > $tmp/work/out.md
'
E${g32_tab}OF
printf x > $g33_relay" false PostToolUse 2 "could not be parsed" || fail=1
g34_relay="$tmp/work/.relays/run1/g34-$stamp.md"; printf 'x\n' > "$g34_relay"
assert_guard_case "g34-uncertain-delimiter-never-matches-a-later-line" "cat <<\$'E\\tOF' > $tmp/work/out.md
body
E${g32_tab}OF
printf x > $g34_relay
E\\tOF" false PostToolUse 2 "could not be parsed" || fail=1
g35_relay="$tmp/work/.relays/run1/g35-$stamp.md"; printf 'x\n' > "$g35_relay"
assert_guard_case "g35-unbalanced-quote-naming-a-relay-is-an-advisory" "printf x > $g35_relay; echo \"it's" false PostToolUse 2 "could not be parsed" || fail=1
assert_guard_case "g36-unbalanced-quote-without-a-relay-stays-silent" "echo \"it's" false PostToolUse 0 "" || fail=1
assert_guard_case "g37-uncertain-with-bare-relative-relays-path-is-an-advisory" "cat <<\$'E\\tOF' > $tmp/work/out.md
'
E${g32_tab}OF
printf x > relays/run1/g37-$stamp.md" false PostToolUse 2 "could not be parsed" || fail=1
assert_guard_case "g38-uncertain-with-dot-relative-relays-path-is-an-advisory" "cat <<\$'E\\tOF' > $tmp/work/out.md
'
E${g32_tab}OF
printf x > ./relays/run1/g38-$stamp.md" false PostToolUse 2 "could not be parsed" || fail=1
# g39-g43: redirections beside cp/mv operands are writes of their own, never operands (final review FR3).
g39_relay="$tmp/work/.relays/run1/g39-$stamp.md"; printf 'x\n' > "$g39_relay"
assert_guard_case "g39-cp-relay-target-with-stderr-to-devnull-still-lints" "cp $tmp/work/a.md $g39_relay 2>/dev/null" false PostToolUse 2 "FAILS lint" || fail=1
assert_guard_case "g40-mv-relay-target-with-stdout-to-log-still-lints" "mv $tmp/work/a.md $g39_relay >$tmp/work/log" false PostToolUse 2 "FAILS lint" || fail=1
g41_relay="$tmp/work/.relays/run1/g41-$stamp.md"; printf 'x\n' > "$g41_relay"
assert_guard_case "g41-cp-elsewhere-with-relay-stderr-and-ordinary-stdout-lints-the-relay" "cp $tmp/work/a.md $tmp/work/out 2>$g41_relay >$tmp/work/log" false PostToolUse 2 "FAILS lint" || fail=1
assert_guard_case "g42-cp-relay-target-with-descriptor-dup-still-lints" "cp $tmp/work/a.md $g39_relay 2>&1" false PostToolUse 2 "FAILS lint" || fail=1
assert_guard_case "g43-cp-from-relay-source-with-stderr-to-devnull-is-silent" "cp $g12_src $tmp/work/out.md 2>/dev/null" false PostToolUse 0 "" || fail=1
assert_guard_case "g44-cp-relay-target-with-input-descriptor-still-lints" "cp $tmp/work/a.md $g39_relay 0</dev/null" false PostToolUse 2 "FAILS lint" || fail=1
assert_guard_case "g45-mv-relay-target-with-input-descriptor-still-lints" "mv $tmp/work/a.md $g39_relay 0<$tmp/work/a.md" false PostToolUse 2 "FAILS lint" || fail=1

# p1-p8 exercise payload normalization directly.  The production break caught
# by these cases is silent lint-nothing for a relay target declared by an
# apply_patch envelope, including targets that require INDEX mode or a noisy
# fallback because no lintable on-disk target can be extracted.
p_clean="$tmp/work/.relays/run1/p-clean-$stamp.md"
p_dirty="$tmp/work/.relays/run1/p-dirty-$stamp.md"
p_index="$tmp/work/.relays/run1/INDEX.md"
cp "$SCRIPT_DIR/fixtures/clean.md" "$p_clean"
cp "$SCRIPT_DIR/fixtures/no-fold-scope.md" "$p_dirty"

payload="$(payload_for_file "$p_clean")"
assert_payload_handler "p1-write-file-regression" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1

command="*** Begin Patch
*** Update File: .relays/run1/$(basename "$p_clean")
*** End Patch"
payload="$(payload_for_command "$command" apply_patch "$tmp/work")"
assert_payload_handler "p2-native-patch-relay-target" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1

command="*** Begin Patch
*** Update File: src/note.md
*** End Patch"
payload="$(payload_for_command "$command" apply_patch "$tmp/work")"
assert_payload_handler "p3-native-patch-nonrelay-is-silent" normalizer "$HOOK" "$payload" 0 "" 0 0 "" || fail=1

assert_payload_handler "p4-unparseable-payload-is-noisy" normalizer "$HOOK" '{not-json' 2 "UNLINTED" 0 0 "" || fail=1

command="*** Begin Patch
*** Update File: .relays/run1/$(basename "$p_clean")
*** Update File: src/note.md
*** End Patch"
payload="$(payload_for_command "$command" apply_patch "$tmp/work")"
assert_payload_handler "p5-mixed-target-patch-lints-relay-once" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1

command="*** Begin Patch
*** Update File: .relays/run1/INDEX.md
*** End Patch"
payload="$(payload_for_command "$command" apply_patch "$tmp/work")"
assert_payload_handler "p6-index-target-is-not-linted" normalizer "$HOOK" "$payload" 0 "" 0 0 "" || fail=1
# p6 (v3 stage A, v3-design-amend-9): an INDEX.md is not a relay; neither hook invokes a linter for it.
payload="$(payload_for_file "$p_index")"
assert_payload_handler "p6-index-write-is-not-linted" normalizer "$HOOK" "$payload" 0 "" 0 0 "" || fail=1
printf 'x\n' > "$p_index"
: > "$spy_log"
python3 -c 'import json,sys; print(json.dumps({"hook_event_name":"PostToolUse","tool_input":{"command":sys.argv[1],"run_in_background":False}}))' "printf x > $p_index" \
  | SPY_LOG="$spy_log" SPY_HANDLER=guard SPY_RC=0 RELAY_LINT_SKILLS_ROOT="$spy_skills" HOME="$tmp/home" PATH="$PATH_NORMAL" \
    "$BASH_BIN" "$BASH_GUARD" 2>"$tmp/stderr"
rc=$?
if [ "$rc" -ne 0 ] || [ -s "$spy_log" ] || [ -s "$tmp/stderr" ]; then
  echo "FAIL p6-index-bash-write-is-not-linted: expected exit 0, no linter call, silent; got $rc" >&2; cat "$spy_log" "$tmp/stderr" >&2; fail=1
else
  echo "PASS p6-index-bash-write-is-not-linted"
fi
# No legacy linter location is a valid fallback (v3-design-amend-9).
legacy_skills="$tmp/legacy-skills"
legacy_home="$tmp/legacy-home"
mkdir -p "$legacy_skills/tools" "$legacy_home/.agents/skills/tools" "$legacy_home/.codex/skills/tools"
for legacy in "$legacy_skills/tools" "$legacy_home/.agents/skills/tools" "$legacy_home/.codex/skills/tools"; do
  printf '%s\n' '#!/usr/bin/env python3' 'from pathlib import Path' \
    'Path(__file__).with_name("legacy-linter.called").touch()' 'raise SystemExit(93)' \
    > "$legacy/relay-lint.py"
  chmod +x "$legacy/relay-lint.py"
done
legacy_relay="$tmp/work/.relays/run1/legacy-$stamp.md"
cp "$SCRIPT_DIR/fixtures/clean.md" "$legacy_relay"
assert_case "no-legacy-linter-fallback-write" "$legacy_relay" "$legacy_skills" "$legacy_home" "$PATH_NORMAL" 2 "UNLINTED" || fail=1
run_bash_guard "printf x >> $legacy_relay" false PostToolUse "$legacy_skills" "$legacy_home" "$PATH_NORMAL"
rc=$?
if [ "$rc" -ne 2 ] || ! grep -Fq "UNLINTED" "$tmp/stderr"; then
  echo "FAIL no-legacy-linter-fallback-bash: expected UNLINTED exit 2, got $rc" >&2; cat "$tmp/stderr" >&2; fail=1
else
  echo "PASS no-legacy-linter-fallback-bash"
fi
for legacy in "$legacy_skills/tools" "$legacy_home/.agents/skills/tools" "$legacy_home/.codex/skills/tools"; do
  if [ -e "$legacy/legacy-linter.called" ]; then
    echo "FAIL no-legacy-linter-fallback: ran decoy in $legacy" >&2
    fail=1
  fi
done

command="*** Begin Patch
*** Update File: .relays/run1/$(basename "$p_clean")
*** Update File: .relays/run1/$(basename "$p_clean")
*** Update File: .relays/run1/$(basename "$p_clean")
*** End Patch"
payload="$(payload_for_command "$command" apply_patch "$tmp/work")"
assert_payload_handler "p6a-repeated-marker-target-lints-once" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1

command="*** Begin Patch
*** Delete File: .relays/run1/$(basename "$p_clean")
*** End Patch"
payload="$(payload_for_command "$command" apply_patch "$tmp/work")"
assert_payload_handler "p7-delete-only-relay-patch-is-noisy" normalizer "$HOOK" "$payload" 2 "UNLINTED" 0 0 "" || fail=1

command="*** Begin Patch
# relay target .relays/run1/$(basename "$p_clean")
*** Update File:
*** End Patch"
payload="$(payload_for_command "$command" apply_patch "$tmp/work")"
assert_payload_handler "p8-empty-target-marker-is-noisy" normalizer "$HOOK" "$payload" 2 "UNLINTED" 0 0 "" || fail=1

# r1-r12 drive the same Bash payload through both configured handlers.  The
# normalizer must cover envelope targets without suppressing the unchanged
# guard's independently recognized redirect target; clean lints stay silent.
bare_patch="apply_patch <<'PATCH'
*** Begin Patch
*** Update File: $p_clean
*** End Patch
PATCH"
payload="$(payload_for_command "$bare_patch" Bash "$tmp/work")"
assert_payload_handler "r1-bare-patch-normalizer-target" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1
assert_payload_handler "r1-bare-patch-guard-also-runs" guard "$BASH_GUARD" "$payload" 0 "" 0 0 "" || fail=1

dirty_patch="apply_patch <<'PATCH'
*** Begin Patch
*** Update File: $p_dirty
*** End Patch
PATCH"
payload="$(payload_for_command "$dirty_patch" Bash "$tmp/work")"
assert_payload_handler "r2-dirty-patch-surfaces-lint-failure" normalizer "$HOOK" "$payload" 2 "SPY-LINT-FAIL" 1 1 "normalizer|$p_dirty" || fail=1
assert_payload_handler "r2-dirty-patch-guard-also-runs" guard "$BASH_GUARD" "$payload" 0 "" 0 0 "" || fail=1

for form in "env RELAY_CASE=1 apply_patch" "/usr/local/bin/apply_patch"; do
  command="$form <<'PATCH'
*** Begin Patch
*** Update File: $p_clean
*** End Patch
PATCH"
  payload="$(payload_for_command "$command" Bash "$tmp/work")"
  case "$form" in env*) case_name="env-prefixed" ;; *) case_name="absolute-path" ;; esac
  assert_payload_handler "r3-$case_name-normalizer-target" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1
  assert_payload_handler "r3-$case_name-guard-also-runs" guard "$BASH_GUARD" "$payload" 0 "" 0 0 "" || fail=1
done

command="cd /tmp && apply_patch <<'PATCH'
*** Begin Patch
*** Update File: $p_clean
*** End Patch
PATCH"
payload="$(payload_for_command "$command" Bash "$tmp/work")"
assert_payload_handler "r4-compound-prefix-normalizer-target" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1
assert_payload_handler "r4-compound-prefix-guard-also-runs" guard "$BASH_GUARD" "$payload" 0 "" 0 0 "" || fail=1

command="printf '%s' patch | apply_patch
*** Begin Patch
*** Update File: $p_clean
*** End Patch"
payload="$(payload_for_command "$command" Bash "$tmp/work")"
assert_payload_handler "r5-piped-patch-normalizer-target" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1
assert_payload_handler "r5-piped-patch-guard-also-runs" guard "$BASH_GUARD" "$payload" 0 "" 0 0 "" || fail=1

payload="$(payload_for_command "echo hi > $p_clean" Bash "$tmp/work")"
assert_payload_handler "r6-nonpatch-relay-write-normalizer-silent" normalizer "$HOOK" "$payload" 0 "" 0 0 "" || fail=1
assert_payload_handler "r6-nonpatch-relay-write-guard-covers-target" guard "$BASH_GUARD" "$payload" 0 "" 0 1 "guard|$p_clean" || fail=1

payload="$(payload_for_command "echo hi > $tmp/work/src/note.md" Bash "$tmp/work")"
assert_payload_handler "r7-nonrelay-normalizer-silent" normalizer "$HOOK" "$payload" 0 "" 0 0 "" || fail=1
assert_payload_handler "r7-nonrelay-guard-silent" guard "$BASH_GUARD" "$payload" 0 "" 0 0 "" || fail=1

command="apply_patch <<'PATCH'
*** Begin Patch
*** Update File: $p_clean
@@
+value > literal
*** End Patch
PATCH"
payload="$(payload_for_command "$command" Bash "$tmp/work")"
assert_payload_handler "r8-body-redirect-marker-normalizer-target" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1
assert_payload_handler "r8-body-redirect-marker-guard-stays-silent" guard "$BASH_GUARD" "$payload" 0 "" 0 0 "" || fail=1

relay_a="$tmp/work/.relays/run1/relay-a-$stamp.md"
relay_b="$tmp/work/.relays/run1/relay-b-$stamp.md"
cp "$SCRIPT_DIR/fixtures/clean.md" "$relay_a"
cp "$SCRIPT_DIR/fixtures/clean.md" "$relay_b"
command="cat > $relay_a <<'EOF'
*** Begin Patch
*** Update File: src/note.md
*** End Patch
EOF"
payload="$(payload_for_command "$command" Bash "$tmp/work")"
assert_payload_handler "r9-marker-data-normalizer-does-not-claim-redirect" normalizer "$HOOK" "$payload" 0 "" 0 0 "" || fail=1
assert_payload_handler "r9-marker-data-guard-covers-redirect" guard "$BASH_GUARD" "$payload" 0 "" 0 1 "guard|$relay_a" || fail=1

command="apply_patch </dev/null; cat > $relay_a <<'EOF'
*** Begin Patch
*** Update File: $relay_b
*** End Patch
EOF"
payload="$(payload_for_command "$command" Bash "$tmp/work")"
assert_payload_handler "r10-marker-data-suffix-normalizer-additive" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$relay_b" || fail=1
assert_payload_handler "r10-marker-data-suffix-guard-lints-real-target" guard "$BASH_GUARD" "$payload" 0 "" 0 1 "guard|$relay_a" || fail=1

payload="$(payload_for_file "$p_clean")"
assert_payload_handler "r11-clean-write-primary-route-silent" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1
payload="$(payload_for_command "$bare_patch" Bash "$tmp/work")"
assert_payload_handler "r12-clean-patch-primary-route-silent" normalizer "$HOOK" "$payload" 0 "" 0 1 "normalizer|$p_clean" || fail=1

# This proves SHIPPED CONFIGURATION, not live host installation.
if python3 -c 'import json,sys
with open(sys.argv[1]) as settings_file:
    d=json.load(settings_file)
expected="bash \"$HOME/.claude/skills/tools/adapters/claude-code/bash-relay-guard.sh\""; events=("PostToolUse","PostToolUseFailure"); assert all(any(e.get("matcher") == "Bash" and any(h.get("type") == "command" and h.get("command") == expected for h in e.get("hooks", [])) for e in d.get("hooks", {}).get(event, [])) for event in events)' "$SETTINGS"; then
  echo "PASS s1-shipped-bash-registration-both-events"
else
  echo "FAIL s1-shipped-bash-registration-both-events: expected Bash guard under PostToolUse and PostToolUseFailure" >&2
  fail=1
fi

# f0 and f4 pin the resolution: the engine CLI in the configured root is the only linter (v3 stage A,
# v3-design-amend-9; the legacy linter ladder that f1-f3 pinned is gone, see no-legacy-linter-fallback).
# PATH is deliberately never a resolver.
# f0: a live configured root beats a conflicting .agents linter.
# f4: no filesystem resolver emits UNLINTED even when PATH carries a decoy.
absent_root="$tmp/no-such-skills-root"
fallback_relay="$tmp/work/.relays/run1/fallback-$stamp.md"
cp "$SCRIPT_DIR/fixtures/clean.md" "$fallback_relay"

confroot_home="$tmp/home-confroot"
mkdir -p "$confroot_home/.agents/skills/tools"
printf '%s\n' '#!/usr/bin/env python3' 'import sys' 'print("DECOY-AGENTS-LINTER", file=sys.stderr)' 'sys.exit(1)' \
  > "$confroot_home/.agents/skills/tools/relay-lint.py"

# PATH is decoy-armed for f0: an ambient relay-lint on the host must never
# be reachable as a silent lower fallthrough, or precedence passes stop being
# exclusive to the claimed winner (R8).
decoy_bin="$tmp/decoy-bin"
mkdir -p "$decoy_bin"
printf '%s\n' '#!/bin/sh' 'echo "DECOY-PATH-LINTER" >&2' 'exit 1' > "$decoy_bin/relay-lint"
chmod +x "$decoy_bin/relay-lint"
PATH_WITH_DECOY="$decoy_bin:$PATH_NORMAL"

assert_case "f0-write-confroot-beats-agents" "$fallback_relay" "$skills_root" "$confroot_home" "$PATH_WITH_DECOY" 0 "" || fail=1
run_bash_guard "printf x >> $fallback_relay" false PostToolUse "$skills_root" "$confroot_home" "$PATH_WITH_DECOY"
rc=$?
if [ "$rc" -ne 0 ] || [ -s "$tmp/stderr" ]; then
  echo "FAIL f0-bash-confroot-beats-agents: expected silent exit 0, got $rc" >&2; cat "$tmp/stderr" >&2; fail=1
else
  echo "PASS f0-bash-confroot-beats-agents"
fi

empty_home="$tmp/home-empty"
mkdir -p "$empty_home"
real_bin="$tmp/real-bin"
mkdir -p "$real_bin"
printf '%s\n' '#!/bin/sh' 'echo "DECOY-PATH-LINTER" >&2' 'exit 1' > "$real_bin/relay-lint"
chmod +x "$real_bin/relay-lint"
PATH_WITH_FAKE="$real_bin:$PATH_NORMAL"

assert_case "f4-write-path-only-is-unlinted" "$fallback_relay" "$absent_root" "$empty_home" "$PATH_WITH_FAKE" 2 "UNLINTED" || fail=1
run_bash_guard "printf x >> $fallback_relay" false PostToolUse "$absent_root" "$empty_home" "$PATH_WITH_FAKE"
rc=$?
if [ "$rc" -ne 2 ] || ! grep -Fq "UNLINTED" "$tmp/stderr" || grep -Fq "DECOY-PATH-LINTER" "$tmp/stderr"; then
  echo "FAIL f4-bash-path-only-is-unlinted: expected UNLINTED exit 2 without PATH execution, got $rc" >&2; cat "$tmp/stderr" >&2; fail=1
else
  echo "PASS f4-bash-path-only-is-unlinted"
fi

# l1 pins D1's byte-identity mandate: the resolution ladder must stay
# byte-identical across both hook entry points (variants Task 4 Step 2 extraction).
awk '/^if \[ -f "\$skills_root\/tools\/relay" \] && \[ -d "\$skills_root\/tools\/relay_engine" \]; then$/,/^else$/' \
  "$SCRIPT_DIR/relay-lint-posttooluse.sh" > "$tmp/ladder-hook"
awk '/^if \[ -f "\$skills_root\/tools\/relay" \] && \[ -d "\$skills_root\/tools\/relay_engine" \]; then$/,/^else$/' \
  "$SCRIPT_DIR/bash-relay-guard.sh" > "$tmp/ladder-guard"
if [ ! -s "$tmp/ladder-hook" ]; then
  echo "FAIL l1-ladder-byte-identity: empty extraction — awk range did not match" >&2; fail=1
elif ! cmp -s "$tmp/ladder-hook" "$tmp/ladder-guard"; then
  echo "FAIL l1-ladder-byte-identity: resolution ladders differ between hook and guard" >&2
  diff "$tmp/ladder-hook" "$tmp/ladder-guard" >&2; fail=1
else
  echo "PASS l1-ladder-byte-identity"
fi

# k1-k3 pin the H30 edit-tolerant freshness knobs on the write-time hook: the
# strict default still rejects an old authoring stamp, and each supported knob
# lets an edit of an older relay pass without weakening anything else.
knob_relay="$tmp/work/.relays/run1/clean-20200101-000000.md"
cp "$SCRIPT_DIR/fixtures/clean.md" "$knob_relay"
run_hook_env() {
  local file="$1" skills="$2"; shift 2
  printf '{"tool_input":{"file_path":"%s"}}' "$file" | env "$@" RELAY_LINT_SKILLS_ROOT="$skills" HOME="$tmp/home" PATH="$PATH_NORMAL" "$BASH_BIN" "$HOOK" 2>"$tmp/stderr"
}
run_hook_env "$knob_relay" "$skills_root"
rc=$?
if [ "$rc" -ne 2 ] || ! grep -Fq "in the past" "$tmp/stderr"; then
  echo "FAIL k1-strict-default-rejects-old-stamp: expected exit 2 with drift error, got $rc" >&2; cat "$tmp/stderr" >&2; fail=1
else
  echo "PASS k1-strict-default-rejects-old-stamp"
fi
run_hook_env "$knob_relay" "$skills_root" RELAY_LINT_NO_FRESHNESS=1
rc=$?
if [ "$rc" -ne 0 ] || [ -s "$tmp/stderr" ]; then
  echo "FAIL k2-no-freshness-knob-passes-old-stamp: expected silent exit 0, got $rc" >&2; cat "$tmp/stderr" >&2; fail=1
else
  echo "PASS k2-no-freshness-knob-passes-old-stamp"
fi
run_hook_env "$knob_relay" "$skills_root" RELAY_LINT_MAX_DRIFT_MINUTES=99999999
rc=$?
if [ "$rc" -ne 0 ] || [ -s "$tmp/stderr" ]; then
  echo "FAIL k3-max-drift-knob-passes-old-stamp: expected silent exit 0, got $rc" >&2; cat "$tmp/stderr" >&2; fail=1
else
  echo "PASS k3-max-drift-knob-passes-old-stamp"
fi

check_e3_missing_launcher() {
  local tools_copy="$tmp/e3-no-launcher-tools" target="$tmp/e3-no-launcher-root"
  cp -R "$TOOLS_DIR" "$tools_copy" || return 1
  rm "$tools_copy/adt-operator-check" || return 1
  if TOOLS_DIR="$tools_copy" stage_engine_root "$target" A 2>"$tmp/e3-staging.err"; then
    echo "FAIL e3-staging-missing-launcher-fails: staging accepted the missing launcher"
    return 1
  fi
  if ! grep -Fq 'adt-operator-check' "$tmp/e3-staging.err"; then
    echo "FAIL e3-staging-missing-launcher-fails: expected the launcher copy to fail"
    cat "$tmp/e3-staging.err" >&2
    return 1
  fi
  echo "PASS e3-staging-missing-launcher-fails"
}
check_e3_missing_launcher || fail=1

# E3 activation proves the documented shared-root refresh route with the
# real bundled engine.  The break this catches is a hook that falls back to
# standalone lint or a relay executable that reports the wrong install bytes.
e3_shared_root="$tmp/e3-shared-root"
if ! e3_expected_kit="$(PYTHONPATH="$TOOLS_DIR" python3 -c \
  'from relay_engine.version import KIT_VERSION; print(KIT_VERSION)')"; then
  echo "FAIL e3-kit-version: could not read the canonical kit version" >&2
  exit 1
fi
if ! stage_engine_root "$e3_shared_root" A; then
  echo "FAIL e3-shared-vA-staging: could not stage the engine roster" >&2
  exit 1
fi
e3_shared_a_fingerprint="$(expected_engine_fingerprint "$e3_shared_root/tools")"
assert_case_engine_json_origin "e3-shared-vA-hook-engine-json" "$engine_dirty" "$e3_shared_root" "$tmp/home" "$PATH_NORMAL" 2 A || fail=1
assert_relay_version "e3-shared-vA-version-triad" "$e3_shared_root/tools/relay" "$e3_shared_root/tools" "$e3_expected_kit" "$e3_shared_a_fingerprint" || fail=1
e3_shared_candidate="$tmp/e3-shared-candidate"
if ! stage_engine_root "$e3_shared_candidate" B; then
  echo "FAIL e3-shared-vB-staging: could not stage the engine roster" >&2
  exit 1
fi
e3_shared_b_fingerprint="$(expected_engine_fingerprint "$e3_shared_candidate/tools")"
printf '%s\n' stale > "$e3_shared_root/tools/stale-sentinel"
e3_shared_refresh="$(refresh_shared_root "$e3_shared_candidate/tools" "$e3_shared_root")"
if [ "$e3_shared_a_fingerprint" = "$e3_shared_b_fingerprint" ]; then
  echo "FAIL e3-shared-refresh-distinct-fingerprints: vA and vB fingerprints match" >&2
  fail=1
else
  echo "PASS e3-shared-refresh-distinct-fingerprints"
fi
e3_shared_backup="$(printf '%s\n' "$e3_shared_refresh" | sed -n 's/^backup=//p')"
if [ -z "$e3_shared_backup" ] || [ ! -d "$e3_shared_backup" ]; then
  echo "FAIL e3-shared-refresh-preserves-backup: previous active tree not retained" >&2
  fail=1
else
  echo "PASS e3-shared-refresh-preserves-backup"
  if [ ! -e "$e3_shared_backup/stale-sentinel" ]; then
    echo "FAIL e3-shared-refresh-backup-retains-previous-bytes: backup lost old sentinel" >&2
    fail=1
  else
    echo "PASS e3-shared-refresh-backup-retains-previous-bytes"
  fi
  assert_relay_version "e3-shared-backup-version-triad" "$e3_shared_backup/relay" "$e3_shared_backup" "$e3_expected_kit" "$e3_shared_a_fingerprint" || fail=1
fi
if [ -e "$e3_shared_root/tools/tools" ]; then
  echo "FAIL e3-shared-refresh-no-nested-tools: active tree contains tools/tools" >&2
  fail=1
else
  echo "PASS e3-shared-refresh-no-nested-tools"
fi
if [ -e "$e3_shared_root/tools/stale-sentinel" ]; then
  echo "FAIL e3-shared-refresh-no-stale-sentinel: old sentinel remains active" >&2
  fail=1
else
  echo "PASS e3-shared-refresh-no-stale-sentinel"
fi
assert_case_engine_json_origin "e3-shared-vB-hook-engine-json" "$engine_dirty" "$e3_shared_root" "$tmp/home" "$PATH_NORMAL" 2 B || fail=1
assert_relay_version "e3-shared-vB-version-triad" "$e3_shared_root/tools/relay" "$e3_shared_root/tools" "$e3_expected_kit" "$e3_shared_b_fingerprint" || fail=1

# E3 activation also proves that a version-qualified plugin cache remains at
# the configured root after an update and changes only after an explicit
# repoint.  Decoy fallback roots make any search beyond the configured prefix
# observable instead of silently succeeding.
e3_plugin_cache="$tmp/e3-plugin-cache"
e3_plugin_old="$e3_plugin_cache/adt-master/2.9.0"
e3_plugin_new="$e3_plugin_cache/adt-master/2.9.1"
e3_plugin_home="$tmp/e3-plugin-home"
if ! stage_engine_root "$e3_plugin_old" A; then
  echo "FAIL e3-plugin-old-staging: could not stage the engine roster" >&2
  exit 1
fi
if ! stage_engine_root "$e3_plugin_new" B; then
  echo "FAIL e3-plugin-new-staging: could not stage the engine roster" >&2
  exit 1
fi
e3_plugin_old_fingerprint="$(expected_engine_fingerprint "$e3_plugin_old/tools")"
e3_plugin_new_fingerprint="$(expected_engine_fingerprint "$e3_plugin_new/tools")"
if [ "$e3_plugin_old_fingerprint" = "$e3_plugin_new_fingerprint" ]; then
  echo "FAIL e3-plugin-staged-distinct-fingerprints: 2.9.0 and 2.9.1 fingerprints match" >&2
  fail=1
else
  echo "PASS e3-plugin-staged-distinct-fingerprints"
fi
stage_unsearched_prefix_decoys "$e3_plugin_home"
assert_case_engine_json_origin "e3-plugin-update-keeps-old-hook-engine-json" "$engine_dirty" "$e3_plugin_old" "$e3_plugin_home" "$PATH_WITH_DECOY" 2 A || fail=1
assert_relay_version "e3-plugin-update-keeps-old-version-triad" "$e3_plugin_old/tools/relay" "$e3_plugin_old/tools" "$e3_expected_kit" "$e3_plugin_old_fingerprint" || fail=1
assert_case_engine_json_origin "e3-plugin-repoint-new-hook-engine-json" "$engine_dirty" "$e3_plugin_new" "$e3_plugin_home" "$PATH_WITH_DECOY" 2 B || fail=1
assert_relay_version "e3-plugin-repoint-new-version-triad" "$e3_plugin_new/tools/relay" "$e3_plugin_new/tools" "$e3_expected_kit" "$e3_plugin_new_fingerprint" || fail=1

adapter_client_log="$tmp/adapter-client-unittest.log"
adapter_client_pyc_before="$tmp/adapter-client-pyc-before"
adapter_client_pyc_after="$tmp/adapter-client-pyc-after"
find "$ROOT/tools" -name '*.pyc' -print | LC_ALL=C sort >"$adapter_client_pyc_before"
if (cd "$ROOT" && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$ROOT/tools" python3 -B -m unittest tools.adapters.tests.test_resolver tools.adapters.tests.test_pending_end_senders tools.adapters.tests.test_sign_in tools.adapters.tests.test_store_locks tools.adapters.tests.test_connect tools.adapters.tests.test_window_key_upgrade tools.adapters.tests.test_delivery_lines >"$adapter_client_log" 2>&1) &&
  awk '
    /^Ran / {
      waiting = ran = ($0 ~ /^Ran [1-9][0-9]* tests? in [0-9]+([.][0-9]+)?s$/)
      ok = 0
      next
    }
    /skipped=/ { skipped = 1 }
    waiting && NF { ok = ($0 == "OK"); waiting = 0 }
    END { exit !(ran && ok && !skipped) }
  ' "$adapter_client_log"; then
  echo "PASS adapter-client unittest"
else
  echo "FAIL adapter-client unittest" >&2
  fail=1
fi
cat "$adapter_client_log" >&2
find "$ROOT/tools" -name '*.pyc' -print | LC_ALL=C sort >"$adapter_client_pyc_after"
adapter_client_pyc_new="$(LC_ALL=C comm -13 "$adapter_client_pyc_before" "$adapter_client_pyc_after")"
if [ -z "$adapter_client_pyc_new" ]; then
  echo "PASS adapter-client unittest writes no bytecode under tools"
else
  echo "FAIL adapter-client unittest writes no bytecode under tools: new .pyc files:" >&2
  printf '%s\n' "$adapter_client_pyc_new" >&2
  fail=1
fi

hook_files_log="$tmp/hook-files-unittest.log"
if (cd "$ROOT" && PYTHONPATH="$ROOT/tools" python3 -m unittest tools.adapters.tests.test_hook_files tools.adapters.tests.test_hooks_cli >"$hook_files_log" 2>&1) &&
  awk '
    /^Ran / {
      waiting = ran = ($0 ~ /^Ran [1-9][0-9]* tests? in [0-9]+([.][0-9]+)?s$/)
      ok = 0
      next
    }
    /skipped=/ { skipped = 1 }
    waiting && NF { ok = ($0 == "OK"); waiting = 0 }
    END { exit !(ran && ok && !skipped) }
  ' "$hook_files_log"; then
  echo "PASS hook-files unittest"
else
  echo "FAIL hook-files unittest" >&2
  fail=1
fi
cat "$hook_files_log" >&2

if ! (cd "$ROOT" && PYTHONPATH="$ROOT/tools" python3 -m unittest tools.adapters.tests.test_authority_hooks tools.adapters.tests.test_pre_tool_use tools.adapters.tests.test_act_contract tools.adapters.tests.test_relay_monitor tools.adapters.tests.test_shell_lex tools.adapters.tests.test_scope_proof tools.adapters.tests.test_window tools.adapters.tests.test_hostlogs tools.adapters.tests.test_seat_record tools.adapters.tests.test_delivery_interface tools.adapters.tests.test_window_record tools.adapters.tests.test_pending_ends 2>"$tmp/unittest.err"); then
  echo "FAIL relay-monitor unittest" >&2; cat "$tmp/unittest.err" >&2; fail=1
else
  echo "PASS relay-monitor unittest"
  cat "$tmp/unittest.err" >&2
fi

exit "$fail"
