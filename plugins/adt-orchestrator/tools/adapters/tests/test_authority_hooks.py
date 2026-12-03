"""Git hook contract tests. Only the not-yet-landed act command is a stand-in."""

import ast
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tools.adapters import hook_files, seat_record


TOOLS = Path(__file__).resolve().parents[2]
ADT = TOOLS / "adt"
ZERO = "0" * 40
OID = "a" * 40
HELD = {
    "outcome": "held", "code": "authority.session-not-current",
    "reason": "this session ended", "remedy": "connect again", "unblocker": "your planner",
}
ALLOW = {"outcome": "allow", "code": "allow"}
NO_SEAT = {"outcome": "no-seat", "code": "no-seat"}


def update(ref):
    return f"refs/heads/topic {OID} {ref} {ZERO}\n"


class GitHookTests(unittest.TestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.scratch / "home space"
        self.repo = self.scratch / "checkout"
        self.repo.mkdir()
        self.home.mkdir()
        self.codex_home = self.scratch / "codex home"
        self.codex_home.mkdir()
        tmpdir = self.scratch / "tmp"
        tmpdir.mkdir()
        self.trace = self.scratch / "act.jsonl"
        script = self.scratch / "stand-in-act.py"
        script.write_text(
            "import json, os, signal, sys, time\n"
            "args = sys.argv[1:]\n"
            "host = args[args.index('--host')+1]\n"
            "with open(os.environ['ACT_TRACE'], 'a') as trace:\n"
            "    trace.write(json.dumps([args, time.monotonic(), "
            "sorted(k for k in os.environ if k.startswith('GIT_'))])+'\\n')\n"
            "reply = json.loads(os.environ['ACT_REPLY'])\n"
            "status, row = reply.get(host, reply['default'])\n"
            "if status == 'hang': time.sleep(60)\n"
            "if status == 'crash': os.kill(os.getpid(), signal.SIGKILL)\n"
            "if row is not None: print(json.dumps(row))\n"
            "print('private act stderr', file=sys.stderr)\n"
            "sys.exit(status)\n"
        )
        launcher = self.home / ".adt/bin/adt"
        launcher.parent.mkdir(parents=True)
        py = shlex.quote(sys.executable)
        launcher.write_text(
            "#!/bin/sh\n"
            f'if [ "$1" = act ]; then shift; exec {py} {shlex.quote(str(script))} "$@"; fi\n'
            f'exec {py} {shlex.quote(str(ADT))} "$@"\n'
        )
        launcher.chmod(0o755)
        self.launcher = launcher
        markers = {"CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID"}
        self.env = {k: v for k, v in os.environ.items()
                    if k not in markers and not k.startswith("GIT_")}
        self.env.update(HOME=str(self.home), TMPDIR=str(tmpdir), CODEX_HOME=str(self.codex_home),
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                        ACT_TRACE=str(self.trace), ACT_REPLY=json.dumps({"default": [0, ALLOW]}))
        self.git("init", "-b", "topic")
        self.git("config", "user.name", "Hook test")
        self.git("config", "user.email", "hook@example.invalid")
        self.git("commit", "--allow-empty", "-m", "base")
        self.hooks = self.repo / ".git/hooks"
        for hook in ("reference-transaction", "pre-push"):
            stub = self.hooks / hook
            stub.write_bytes(hook_files.stub_text(hook))
            stub.chmod(0o755)

    def run_child(self, args, data="", env=None, check=False):
        return subprocess.run(args, cwd=self.repo, env=self.env if env is None else env,
                              input=data, text=True, capture_output=True, check=check, timeout=35)

    def git(self, *args, env=None, check=True):
        return self.run_child(["git", *args], env=env, check=check)

    def hook(self, name="pre-push", data=None, args=None, env=None):
        if data is None:
            data = update("refs/heads/main")
        if args is None:
            args = ("origin", "fixture") if name == "pre-push" else ("prepared",)
        return self.run_child([self.hooks / name, *args], data, env)

    def mark(self, host="claude-code", session="fixture-session"):
        self.env["CLAUDE_CODE_SESSION_ID" if host == "claude-code" else "CODEX_SESSION_ID"] = session

    def record(self, host="claude-code", session="fixture-session"):
        seat_record.write(host, session, "test-seat", "fixture.implementer", "fixture", home=self.home)

    def reply(self, status, row, **hosts):
        self.env["ACT_REPLY"] = json.dumps({"default": [status, row], **hosts})
        self.trace.unlink(missing_ok=True)

    def calls(self):
        return [json.loads(line) for line in self.trace.read_text().splitlines()] if self.trace.exists() else []

    def assert_hook(self, result, status, code=None, *, lines=2):
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("private act stderr", result.stderr)
        if code:
            lines_out = result.stderr.splitlines()
            self.assertEqual(len(lines_out), lines, result.stderr)
            self.assertRegex(lines_out[-2], r"^refused: .+ \(" + re.escape(code) + r"\)$")
            self.assertRegex(lines_out[-1], r"^next: .+")
        else:
            self.assertEqual(result.stderr, "")

    def enter_with(self, before):
        """Inject a boundary fault, stand-in table, or audit into a real launch."""
        probe = self.scratch / "launch-probe.py"
        probe.write_text(
            "import os, runpy, sys\n"
            "adt = sys.argv.pop(1)\n"
            f"sys.path.insert(0, {str(TOOLS)!r})\n"
            + before + "\nrunpy.run_path(adt, run_name='__main__')\n"
        )
        old = self.launcher.read_text()
        py, adt = shlex.quote(sys.executable), shlex.quote(str(ADT))
        old_end = f'exec {py} {adt} "$@"\n'
        self.assertTrue(old.endswith(old_end))
        self.launcher.write_text(old.removesuffix(old_end) +
                                 f'exec {py} {shlex.quote(str(probe))} {adt} "$@"\n')

    def test_unexpected_marked_hook_error_refuses(self):
        self.env["CODEX_THREAD_ID"] = "no-host-id"
        self.enter_with(
            "from relay_engine import guardrail\n"
            "def fail(): raise RuntimeError('not a lookup failure')\n"
            "guardrail.table = fail"
        )
        self.assert_hook(self.hook(), 1, "unanswerable")
        self.assertEqual(self.calls(), [])

    def test_codex_id_wins_over_bare_claudecode_marker(self):
        self.mark("codex", "codex-seat-id")
        self.record("codex", "codex-seat-id")
        self.env["CLAUDECODE"] = "1"
        self.assert_hook(self.hook(), 1, "authority.protected-ref-push")
        self.assertEqual(self.calls(), [])

    def test_table_change_moves_operator_endpoint_from_step_six_to_three(self):
        self.mark()
        self.reply(3, NO_SEAT)
        self.enter_with(
            "from adapters import authority_hooks as hooks\n"
            "table = hooks.guardrail.table()\n"
            "table['effects']['operator-endpoint']['no_seat'] = 'pass'\n"
            "hooks.guardrail.table = lambda: table\n"
            "hooks._push_rows = lambda data, table: iter([hooks.guardrail.Match('operator-endpoint', ref='refs/heads/main')])"
        )
        self.assert_hook(self.hook(), 0)
        calls = self.calls()
        self.assertEqual(len(calls), 1)
        argv, _, _ = calls[0]
        self.assertEqual(argv[argv.index("--effect") + 1], "lookup")

    def test_step_3a_refuses_without_engine_even_without_a_record(self):
        self.mark()
        self.enter_with(
            "from adapters import authority_hooks as hooks\n"
            "hooks._push_rows = lambda data, table: iter([hooks.guardrail.Match('hook-disable')])"
        )
        self.assert_hook(self.hook(), 1, "authority.hook-disable")
        self.assertEqual(self.calls(), [])

    def test_non_push_refusal_uses_matched_code_and_words(self):
        self.mark()
        self.record()
        self.enter_with(
            "from adapters import authority_hooks as hooks\n"
            "hooks._push_rows = lambda data, table: iter([hooks.guardrail.Match('api-ref-write')])"
        )
        result = self.hook()
        self.assert_hook(result, 1, "authority.api-merge-refused")
        self.assertEqual(result.stderr.splitlines(), [
            "refused: a seat may not write a protected branch through the API (authority.api-merge-refused)",
            "next: use the pinned PR merge; ask operator if you cannot",
        ])
        self.assertEqual(self.calls(), [])

    def test_git_deadline_includes_launcher_imports(self):
        self.mark()
        self.record()
        self.enter_with(
            "import time\n"
            "class Delay:\n"
            "    def find_spec(self, name, path=None, target=None):\n"
            "        if name == 'relay_engine.lifecycle_paths': time.sleep(3)\n"
            "        if name == 'adapters.authority_hooks' and os.environ.get('LATE_CLOCK_CONTROL'):\n"
            "            sys.modules['__main__']._GIT_LAUNCH_STARTED = time.monotonic()\n"
            "sys.meta_path.insert(0, Delay())"
        )
        data = f"{ZERO} {OID} refs/heads/topic\n"
        self.assert_hook(self.hook("reference-transaction", data), 0)
        argv, _, _ = self.calls()[0]
        self.assertLess(int(argv[argv.index("--deadline-ms") + 1]), 9000)
        self.trace.unlink()
        self.assert_hook(self.hook("reference-transaction", data,
                                   env={**self.env, "LATE_CLOCK_CONTROL": "1"}), 0)
        argv, _, _ = self.calls()[0]
        self.assertGreaterEqual(int(argv[argv.index("--deadline-ms") + 1]), 9000)

    def test_order_of_2_3(self):
        self.assert_hook(self.hook(), 0)
        self.mark()
        self.record()
        self.assert_hook(self.hook(), 1, "authority.protected-ref-push")
        self.assertEqual(self.calls(), [])
        self.env.pop("CLAUDE_CODE_SESSION_ID")
        self.env["CLAUDECODE"] = "1"
        self.assert_hook(self.hook(), 1, "unanswerable")
        self.assertEqual(self.calls(), [])

    def test_section_9_git_rows(self):
        self.mark()
        self.record()
        for status, row, code in [
            (0, ALLOW, None), (3, NO_SEAT, "fault"), (2, HELD, HELD["code"]),
            (1, {**HELD, "outcome": "deny", "code": "authority.slip-missing"}, "authority.slip-missing"),
            (4, {"outcome": "unavailable", "code": "no-service"}, "no-service"),
            ("crash", None, "fault"),
        ]:
            with self.subTest(status=status, code=code):
                self.reply(status, row)
                result = self.git("commit", "--allow-empty", "-m", "candidate", check=False)
                self.assertEqual(result.returncode == 0, code is None, result.stderr)
                if code:
                    self.assertIn(f"({code})", result.stderr)
                    self.assertNotIn("private act stderr", result.stderr)
                self.assertEqual(len(self.calls()), 1)
                args, _, git_vars = self.calls()[0]
                self.assertIn("--seat", args)
                self.assertEqual(git_vars, [])

    def test_reftx_prepared_only(self):
        self.mark()
        self.record()
        for name in ("committed", "aborted"):
            self.assert_hook(self.hook("reference-transaction", f"{ZERO} {OID} refs/heads/topic\n",
                                       (name,)), 0)
        self.assertEqual(self.calls(), [])
        self.git("commit", "--allow-empty", "-m", "prepared")
        self.assertEqual(len(self.calls()), 1)

    def test_reftx_new_versus_reachable(self):
        origin = self.scratch / "origin"
        self.run_child(["git", "clone", str(self.repo), str(origin)], check=True)
        for args in [("config", "user.name", "Hook test"), ("config", "user.email", "hook@example.invalid"),
                     ("checkout", "-B", "main"), ("commit", "--allow-empty", "-m", "remote commit")]:
            subprocess.run(["git", "-C", origin, *args], env=self.env, check=True, capture_output=True)
        base = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("remote", "add", "origin", str(origin))
        self.mark()
        self.record()
        self.git("commit", "--allow-empty", "-m", "local commit")
        self.git("fetch", "origin", "main:main")
        self.assertEqual(len(self.calls()), 2)
        self.trace.unlink()
        self.git("checkout", "-B", "existing", "main")
        self.git("checkout", "-B", "ff", base)
        self.git("fetch", "origin")
        self.git("merge", "--ff-only", "origin/main")
        self.assertEqual(self.calls(), [])

    def test_reftx_new_versus_reachable_detached_head(self):
        self.git("checkout", "-b", "main")
        tree = self.git("rev-parse", "HEAD^{tree}").stdout.strip()
        witness = self.scratch / "prepared.txt"
        saved = self.hooks / "reference-transaction.adt-local"
        saved.write_text('#!/bin/sh\n[ "$1" != prepared ] || cat >> '
                         + shlex.quote(str(witness)) + '\n')
        saved.chmod(0o755)
        self.mark()
        self.record()
        for command in (("checkout", "--detach"), ("update-ref", "--no-deref", "HEAD")):
            with self.subTest(command=command):
                self.git("symbolic-ref", "HEAD", "refs/heads/main")
                new = self.run_child(["git", "commit-tree", tree], "fresh " + command[0] + "\n", check=True).stdout.strip()
                self.reply(0, ALLOW)
                witness.unlink(missing_ok=True)
                self.git(*command, new)
                self.assertTrue(witness.is_file(), "Git did not fire prepared")
                self.assertIn((new, "HEAD"), [tuple(line.split()[1:]) for line in witness.read_text().splitlines()])
                calls = self.calls()
                self.assertEqual(len(calls), 1, "the prepared HEAD update went unjudged")
                args = calls[0][0]
                self.assertEqual(args[args.index("--head") + 1], new)
                self.assertEqual(args[args.index("--ref") + 1], "HEAD")

    def test_reftx_failed_probe_is_still_a_candidate(self):
        self.mark()
        self.record()
        actual_git = shutil.which("git", path=self.env.get("PATH"))
        tools = self.scratch / "test-bin"
        tools.mkdir()
        shim = tools / "git"
        shim.write_text('#!/bin/sh\n[ "$1" != rev-list ] || exit 128\n'
                        f'exec {shlex.quote(actual_git)} "$@"\n')
        shim.chmod(0o755)
        self.env["PATH"] = str(tools) + os.pathsep + self.env["PATH"]
        data = f"{ZERO} {OID} refs/heads/topic\n"
        self.assert_hook(self.hook("reference-transaction", data), 0)
        self.assertIn("--seat", self.calls()[0][0])
        seat_record.record_path("claude-code", "fixture-session", home=self.home).unlink()
        self.reply(3, NO_SEAT)
        self.assert_hook(self.hook("reference-transaction", data), 0)
        self.assertIn("--no-record", self.calls()[0][0])

    def test_reftx_reachability_shares_the_engine_budget(self):
        self.mark()
        actual_git = shutil.which("git", path=self.env.get("PATH"))
        tools = self.scratch / "budget-bin"
        tools.mkdir()
        shim = tools / "git"
        shim.write_text('#!/bin/sh\nif [ "$1" = rev-list ]; then sleep 0.2; exit 128; fi\n'
                        f'exec {shlex.quote(actual_git)} "$@"\n')
        shim.chmod(0o755)
        self.env["PATH"] = str(tools) + os.pathsep + self.env["PATH"]
        data = f"{ZERO} {OID} refs/heads/topic\n"
        for seat, limit in ((False, 1000), (True, 10000)):
            with self.subTest(seat=seat):
                if seat:
                    self.record()
                self.reply(0 if seat else 3, ALLOW if seat else NO_SEAT)
                self.assert_hook(self.hook("reference-transaction", data), 0)
                calls = self.calls()
                self.assertEqual(len(calls), 1)
                args = calls[0][0]
                self.assertIn("--seat" if seat else "--no-record", args)
                budget = int(args[args.index("--deadline-ms") + 1])
                self.assertGreater(budget, 0)
                self.assertLessEqual(budget, limit - 160)

    def test_prepush_every_line(self):
        self.mark()
        self.record()
        first = update("refs/heads/side") + update("refs/heads/other")
        self.assert_hook(self.hook(data=first), 0)
        self.assert_hook(self.hook(data=first + update("refs/heads/main")), 1,
                         "authority.protected-ref-push")
        self.assert_hook(self.hook(data="malformed\n"), 1, "unanswerable")
        self.assertEqual(self.calls(), [])

    def test_lookup_forms(self):
        self.mark()
        for status, row, want in [
            (3, NO_SEAT, None), ("crash", None, None), (0, None, None),
            (6, {"outcome": "seat", "code": "seat", "seat": "test-seat"}, "authority.protected-ref-push"),
            (0, {"outcome": "seat", "code": "seat", "seat": "test-seat"}, "fault"),
            (2, HELD, HELD["code"]), (5, {"outcome": "usage", "code": "usage"}, "fault"),
            *[(4, {"outcome": "unavailable", "code": code}, None)
              for code in ("no-service", "connect-refused", "deadline", "fault")],
            *[(4, {"outcome": "unavailable", "code": code}, code)
              for code in ("unanswerable", "seat-found-unavailable")],
        ]:
            with self.subTest(status=status, row=row):
                self.reply(status, row)
                self.assert_hook(self.hook(), 0 if want is None else 1, want)
                self.assertEqual(len(self.calls()), 1)
                argv, _, git_vars = self.calls()[0]
                self.assertEqual(argv[argv.index("--effect") + 1], "lookup")
                self.assertIn("--no-record", argv)
                self.assertEqual(git_vars, [])

    def test_codex_git_marking(self):
        self.mark("codex", "root-id")
        self.record("codex", "root-id")
        self.env["CODEX_THREAD_ID"] = "child-id"
        self.enter_with(
            "from pathlib import Path\n"
            "root = Path(os.environ['CODEX_HOME'])\n"
            "def audit(event, args):\n"
            "    if event == 'open' and isinstance(args[0], (bytes, str)):\n"
            "        if Path(os.fsdecode(args[0])).absolute().is_relative_to(root):\n"
            "            raise AssertionError('hook opened CODEX_HOME')\n"
            "sys.addaudithook(audit)"
        )
        self.assert_hook(self.hook(), 1, "authority.protected-ref-push")
        self.env.pop("CODEX_SESSION_ID")
        self.assert_hook(self.hook(), 1, "unanswerable")
        self.assertEqual(self.calls(), [])
        self.mark("codex", "no-record")
        self.reply(3, NO_SEAT)
        self.assert_hook(self.hook(), 0)

    def test_one_deadline_git(self):
        self.mark()
        self.record()
        self.reply("hang", None)
        started = time.monotonic()
        result = self.git("commit", "--allow-empty", "-m", "deadline control", check=False)
        self.assertLess(time.monotonic() - started, 13)  # includes Git and the installed stub
        self.assertIn("(deadline)", result.stderr)
        self.assertIn("waiting for the engine to answer (up to 10 s)…", result.stderr)
        self.assertNotEqual(result.returncode, 0)

    def test_slow_saved_hook(self):
        self.mark()
        self.record()
        self.reply("hang", None)
        saved = self.hooks / "reference-transaction.adt-local"
        saved_trace = self.scratch / "saved-hook.json"
        py = shlex.quote(sys.executable)
        import_code = "import json, sys, time; payload = sys.stdin.read(); time.sleep(13); print(json.dumps([time.monotonic(), payload]))"
        saved.write_text(f'#!/bin/sh\n[ "$1" = prepared ] || exit 0\n'
                         f'{py} -c {shlex.quote(import_code)} > {shlex.quote(str(saved_trace))}\n')
        saved.chmod(0o755)
        result = self.git("commit", "--allow-empty", "-m", "saved hook", check=False)
        end, payload = json.loads(saved_trace.read_text())
        self.assertIn("refs/heads/topic", payload)
        argv, started, _ = self.calls()[0]
        self.assertGreaterEqual(started, end)
        self.assertGreater(int(argv[argv.index("--deadline-ms") + 1]), 9000)
        self.assertLessEqual(int(argv[argv.index("--deadline-ms") + 1]), 10000)
        self.assertIn("(deadline)", result.stderr)
        self.assertLess(time.monotonic() - end, 13)  # includes the final Git hook state
        saved.write_text('#!/bin/sh\n[ "$1" != prepared ]\n')
        self.trace.unlink()
        self.assertNotEqual(self.git("commit", "--allow-empty", "-m", "local refuses", check=False).returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_helper_claude(self):
        self.mark()
        self.record()
        self.git("commit", "--allow-empty", "-m", "helper")
        args, _, _ = self.calls()[0]
        self.assertEqual(args[args.index("--host-session") + 1], "fixture-session")
        self.assertEqual(args[args.index("--seat") + 1], "test-seat")

    def test_unreadable_record_blocks_marked_commit(self):
        self.mark()
        self.record()
        record = seat_record.record_path("claude-code", "fixture-session", home=self.home)
        record.write_text("{")
        result = self.git("commit", "--allow-empty", "-m", "unreadable", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("(unanswerable)", result.stderr)
        self.assertEqual(self.calls(), [])

    def test_both_host_ids(self):
        self.mark()
        self.mark("codex")
        self.reply(3, NO_SEAT)
        self.assert_hook(self.hook(), 0)
        self.assertEqual({args[args.index("--host")+1] for args, _, _ in self.calls()},
                         {"claude-code", "codex"})
        for host in ("claude-code", "codex"):
            with self.subTest(host=host):
                self.reply(3, NO_SEAT, **{host: [6, {"outcome": "seat", "seat": "test-seat"}]})
                self.assert_hook(self.hook(), 1, "unanswerable")
                self.assertTrue(all(args[args.index("--effect") + 1] == "lookup"
                                    for args, _, _ in self.calls()))
        self.reply(4, {"outcome": "unavailable", "code": "no-service"})
        self.assert_hook(self.hook(), 0)
        self.record("codex")
        self.assert_hook(self.hook(), 1, "unanswerable")

    def test_marked_without_home_is_unanswerable(self):
        self.mark()
        env = self.env.copy()
        env.pop("HOME")
        self.assert_hook(self.run_child([sys.executable, ADT, "hook", "pre-push", "origin",
                                         "fixture"], update("refs/heads/main"), env),
                         10, "unanswerable")

    def test_ended_session_without_record_is_not_current(self):
        self.mark()
        self.reply(2, HELD)
        self.assert_hook(self.hook(), 1, HELD["code"])
        result = self.git("commit", "--allow-empty", "-m", "ended", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("(authority.session-not-current)", result.stderr)
        self.assertEqual([args[args.index("--effect") + 1] for args, _, _ in self.calls()],
                         ["lookup", "commit"])


class DecisionTests(unittest.TestCase):
    def setUp(self):
        codex_home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": codex_home}))

    def test_steps_3_and_6_follow_table(self):
        from tools.adapters.authority_hooks import Who, decide
        from relay_engine import guardrail

        table = guardrail.table()
        table["effects"]["new-effect"] = {"no_seat": "pass", "hook_codes": ["authority.new-effect"]}
        row = guardrail.Match("new-effect")
        expected = {None: (6, "refuse"), "pass": (3, "lookup"), "refuse": (6, "refuse")}
        for value, want in expected.items():
            with self.subTest(value=value):
                choice = decide(Who("none"), row, value, False, table=table)
                self.assertEqual((choice.step, choice.action, choice.code), (*want, "authority.new-effect"))

        for effect, data in table["effects"].items():
            if effect in ("commit", "hook-disable"):
                continue
            with self.subTest(effect=effect):
                choice = decide(Who("none"), guardrail.Match(effect), data["no_seat"], False, table=table)
                want = (3, "probe-merge") if effect == "pr-merge" else expected[data["no_seat"]]
                self.assertEqual((choice.step, choice.action), want)
                if effect != "pr-merge":
                    self.assertEqual(choice.code, data["hook_codes"][0])
        stop = guardrail.classify_tool("Bash", {"command": "adt engine stop --instruction R1"}, ())
        self.assertEqual(stop.effect, "operator-only")
        for kind in ("none", "seat"):
            choice = decide(Who(kind), stop, "refuse", False, table=table)
            self.assertEqual((choice.step, choice.action, choice.code), (6, "refuse", "authority.operator-only"))

    def test_step_2a_reads_only_its_own_record_without_an_act(self):
        from tools.adapters.authority_hooks import Who, marking_from_git_env

        with tempfile.TemporaryDirectory() as path:
            home = Path(path)
            seat_record.write("codex", "session", "id", "fixture.implementer", "project", home=home)
            self.assertEqual(marking_from_git_env({"CODEX_SESSION_ID": "session"}, home=home),
                             Who("seat", "codex", "session", "id", "fixture.implementer"))
            self.assertEqual(marking_from_git_env({"CODEX_SESSION_ID": "another"}, home=home),
                             Who("none", "codex", "another"))
            self.assertEqual(marking_from_git_env({}, home=home), Who("unmarked"))
            self.assertEqual(marking_from_git_env({"CLAUDECODE": "1"}, home=home), Who("unanswerable"))

    def test_bounds_constants(self):
        from tools.adapters import authority_hooks

        expected = {
            "PRETOOLUSE_DEADLINE_S": 12.0, "GIT_HOOK_DEADLINE_S": 12.0,
            "AFTER_MERGE_DEADLINE_S": 10.0, "PROMPT_DEADLINE_S": 5.0,
            "WAITING_LINE_AFTER_S": 2.0, "ACT_MAX_S": 10.0, "ACT_MARGIN_S": 0.5,
            "PROBE_MAX_S": 1.0, "PROBE_MARGIN_S": 0.5,
            "TARGET_READ_MAX_S": 3.0, "TARGET_READ_MARGIN_S": 1.5,
        }
        for name, want in expected.items():
            with self.subTest(name=name):
                self.assertEqual(getattr(authority_hooks, name), want)
        self.assertEqual(seat_record.TRANSACTION_WAIT_S, 15.0)
        self.assertEqual(hook_files.DECISION_CHILD_S, 10.0)
        self.assertEqual(hook_files.GIT_FLOOR, (2, 26))

    def test_no_tracing_left(self):
        forbidden = re.compile(
            r"\.claude/projects\b|archived_sessions\b|CODEX_HOME.{0,30}\bsessions\b|"
            r"""\.adt/marks\b|getppid|/proc/.+?/stat\b|["']ps["']"""
        )
        allowed = {"commit", "pr-merge", "lookup"}

        def effect_violations(source):
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, (ast.List, ast.Tuple)):
                    literals = [item.value if isinstance(item, ast.Constant) else None for item in node.elts]
                    if "act" in literals and "--effect" in literals:
                        flag = literals.index("--effect")
                        if flag + 1 >= len(literals) or literals[flag + 1] not in allowed:
                            yield node.lineno
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_ask":
                    if len(node.args) < 3 or not isinstance(node.args[2], ast.Constant) or node.args[2].value not in allowed:
                        yield node.lineno

        self.assertRegex('Path.home() / ".claude/projects"', forbidden)
        self.assertEqual(list(effect_violations('["adt", "act", "--effect", "sync"]')), [1])
        adapter_root = TOOLS / "adapters"
        paths = sorted(set(adapter_root.glob("*hook*.py")) | {adapter_root / "seat_record.py"})
        self.assertIn(adapter_root / "authority_hooks.py", paths)
        for path in paths:
            with self.subTest(name=path.name):
                source = path.read_text()
                self.assertNotRegex(source, forbidden)
                self.assertEqual(list(effect_violations(source)), [])


if __name__ == "__main__":
    unittest.main()
