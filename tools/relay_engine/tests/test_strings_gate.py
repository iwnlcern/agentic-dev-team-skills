import ast
import argparse
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import re
import tempfile
import unittest

from relay_engine import cli, strings


FORBIDDEN_ATTRS = {"__closure__", "__globals__", "__dict__", "__wrapped__",
                   "__getattribute__"}
FORBIDDEN_IMPORTS = {"logging", "subprocess", "inspect"}
SINK_ATTRS = {"stdout", "stderr", "__stdout__", "__stderr__"}

PRIVATE_DESCRIPTOR_SITES = frozenset({
    ('api_service', '_read_idle_receipt', 'fdopen', 'fd'),
    ('api_service', '_write_private_frame', 'fdopen', 'fd'),
    ('api_service', '_write_private_frame', 'write', 'fd'),
    ('api_service', '_publish_locator', 'fdopen', 'fd'),
    ('api_operator_bridge', '_publish', 'fdopen', 'descriptor'),
    ('api_writer', '_write_stop_record', 'fdopen', 'fd'),
    ('cli', '_append_diagnostic', 'write', 'fd'),
    ('owner_start', '_read_receipt', 'fdopen', 'fd'),
    ('owner_start', '_stage_receipt', 'fdopen', 'fd'),
    ('owner_start', '_run_child', 'fdopen', 'idle_read'),
    ('owner_start', '_run_child', 'fdopen', 'idle_write'),
    ('owner_start', '_run_child', 'fdopen', 'retire_read'),
    ('owner_start', '_run_child', 'fdopen', 'retire_write'),
    ('owner_start', '_run_isolated_child', 'fdopen', 'idle_read'),
    ('owner_start', '_run_isolated_child', 'fdopen', 'idle_write'),
    ('owner_start', '_run_isolated_child', 'fdopen', 'retire_read'),
    ('owner_start', '_run_isolated_child', 'fdopen', 'retire_write'),
    ('store_layout', '_read_frame', 'fdopen', 'fd'),
    ('store_layout', '_replace', 'fdopen', 'fd'),
    ('store_migrate', '_prepared_receipt', 'fdopen', 'file_fd'),
    ('serve_diagnostics', '_append', 'write', 'fd'),
    ('store_steps', '_marker_inventory', 'fdopen', 'fd'),
    ('store_steps', '_marker_preimage', 'fdopen', 'manifest_fd'),
})


def storage_term_matches(readme_text=None, inventory=None, parser=None):
    expression = re.compile(r"sqlite|database|ledger", re.IGNORECASE)
    package = Path(__file__).parents[1]
    if readme_text is None:
        readme_text = (package / "README.md").read_text(encoding="utf-8")
    if inventory is None:
        inventory = strings.INVENTORY
    if parser is None:
        parser = cli.build_parser()
    surface = [("README", readme_text),
               ("help:<root>", parser.format_help())]
    surface.extend(("inventory:" + key, value)
                   for key, value in sorted(inventory.items()))

    def subparsers(parser):
        return next((action for action in parser._actions
                     if isinstance(action, argparse._SubParsersAction)), None)

    def visit(parser, prefix=()):
        action = subparsers(parser)
        if action is None:
            return
        for name, child in sorted(action.choices.items()):
            command = prefix + (name,)
            surface.append(("help:" + " ".join(command),
                            child.format_help()))
            if any(isinstance(action, argparse._SubParsersAction)
                   for action in child._actions):
                visit(child, command)

    visit(parser)
    return [(name, match.group(0)) for name, value in surface
            for match in expression.finditer(value)]


def _slips_family_key(module, function, key):
    stem = {
        "unavailable_words": "authority-unavailable-",
        "session_not_current_words": "authority-not-current-",
    }.get(function)
    if module != "slips" or stem is None:
        return False
    if not isinstance(key, ast.BinOp) or not isinstance(key.op, ast.Add):
        return False
    while isinstance(key, ast.BinOp) and isinstance(key.op, ast.Add):
        key = key.left
    return isinstance(key, ast.Constant) and key.value == stem


def gate_violations(paths):
    violations = []
    for path in paths:
        module = os.path.splitext(os.path.basename(path))[0]
        with open(path, encoding="utf-8") as source:
            tree = ast.parse(source.read(), filename=path)
        sys_aliases = {"sys"}
        os_aliases = {"os"}
        direct_sys_sinks = set()
        for imported in ast.walk(tree):
            if isinstance(imported, ast.Import):
                for alias in imported.names:
                    if alias.name == "sys":
                        sys_aliases.add(alias.asname or alias.name)
                    if alias.name == "os":
                        os_aliases.add(alias.asname or alias.name)
            elif (isinstance(imported, ast.ImportFrom) and
                  imported.module == "sys"):
                for alias in imported.names:
                    if alias.name in SINK_ATTRS:
                        direct_sys_sinks.add(alias.asname or alias.name)
        parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node

        def enclosing_function(node):
            cur = node
            while cur in parents:
                cur = parents[cur]
                if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return cur
            return None

        seal_launches = 0
        for node in ast.walk(tree):
            owner = enclosing_function(node)
            fn = owner.name if owner is not None else None
            tmutil_site = (module == "seal_wiring" and isinstance(owner, ast.FunctionDef)
                           and owner.name == "_spawn_tmutil" and parents.get(owner) is tree)
            if module == "seal_wiring" and isinstance(node, ast.Name) and node.id == "_spawn_tmutil":
                parent = parents.get(node)
                cls = parents.get(owner)
                if not (isinstance(parent, ast.Call) and parent.func is node and fn == "run"
                        and isinstance(cls, ast.ClassDef) and cls.name == "TmutilCustody"
                        and parents.get(cls) is tree):
                    violations.append((module, node.lineno, "tmutil launch outside custody run"))
            if (module == "seal_wiring" and isinstance(node, ast.Name) and
                    node.id == "subprocess" and
                    not (isinstance(parents.get(node), ast.Attribute) and parents[node].value is node)):
                violations.append((module, node.lineno, "bare subprocess reference"))
            if (module == "rules" and isinstance(node, ast.Name) and
                    node.id == "subprocess" and
                    not (isinstance(parents.get(node), ast.Attribute) and
                         parents[node].value is node)):
                violations.append((module, node.lineno,
                                   "bare subprocess reference"))
            if (module == "rules" and isinstance(node, ast.ImportFrom) and
                    any(alias.name == "__import__" for alias in node.names)):
                violations.append((module, node.lineno, "forbidden dynamic import binding"))
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = ([a.name.split(".")[0] for a in node.names]
                         if isinstance(node, ast.Import) else
                         [str(node.module).split(".")[0]])
                for name in names:
                    git_import = (name == "subprocess" and module == "rules" and
                                  isinstance(node, ast.Import) and
                                  all(alias.name == "subprocess" and alias.asname is None
                                      for alias in node.names if alias.name.split(".")[0] == "subprocess"))
                    tmutil_import = (
                        name == "subprocess" and module == "seal_wiring"
                        and isinstance(node, ast.Import) and parents.get(node) is tree
                        and any(alias.name == name and alias.asname is None for alias in node.names)
                        and all(alias.name == name and alias.asname is None
                                for alias in node.names if alias.name.split(".")[0] == name)
                    )
                    if ((name in FORBIDDEN_IMPORTS and not (git_import or tmutil_import)) or
                            (module == "rules" and name in {"asyncio", "pty", "multiprocessing"})):
                        violations.append((module, node.lineno,
                                           "forbidden import " + name))
            if module == "rules" and (
                    (isinstance(node, ast.Name) and node.id == "__import__") or
                    (isinstance(node, ast.Attribute) and node.attr == "__import__")):
                violations.append((module, node.lineno, "forbidden dynamic import"))
            if isinstance(node, ast.Call):
                if (module == "rules" and isinstance(node.func, ast.Name) and
                        node.func.id == "_xroot_start_git"):
                    keywords = {keyword.arg: keyword.value for keyword in node.keywords}
                    for stream in ("stdout", "stderr"):
                        value = keywords.get(stream)
                        if not (isinstance(value, ast.Attribute) and
                                isinstance(value.value, ast.Name) and
                                value.value.id == "subprocess" and
                                value.attr in {"PIPE", "DEVNULL"}):
                            violations.append((module, node.lineno,
                                               "unrouted Git " + stream))
                if isinstance(node.func, ast.Name) and node.func.id == "print":
                    violations.append((module, node.lineno, "print call"))
                if isinstance(node.func, ast.Attribute):
                    base = node.func.value
                    if (module == "rules" and isinstance(base, ast.Name) and
                            base.id == "subprocess" and node.func.attr == "Popen"):
                        if fn != "_xroot_start_git":
                            violations.append((module, node.lineno,
                                               "Popen outside Git seam"))
                        else:
                            keywords = {keyword.arg: keyword.value for keyword in node.keywords}
                            for stream in ("stdout", "stderr"):
                                value = keywords.get(stream)
                                if not (isinstance(value, ast.Name) and value.id == stream):
                                    violations.append((module, node.lineno,
                                                       "unforwarded Git " + stream))
                    git_pipe_write = (
                        module == "rules" and fn == "_flush" and
                        node.func.attr == "write" and node.args and
                        isinstance(node.args[0], ast.Attribute) and
                        node.args[0].attr == "_input" and
                        isinstance(node.args[0].value, ast.Name) and
                        node.args[0].value.id == "self")
                    snapshot_file_write = (
                        module == "queries" and
                        fn == "write_snapshot" and
                        node.func.attr == "write" and node.args and
                        isinstance(node.args[0], ast.Call) and
                        isinstance(node.args[0].func, ast.Attribute) and
                        node.args[0].func.attr == "fileno" and
                        isinstance(node.args[0].func.value, ast.Name) and
                        node.args[0].func.value.id == "stream" and
                        not node.args[0].args and not node.args[0].keywords)
                    operand = node.args[0] if node.args else None
                    private_descriptor = (
                        isinstance(operand, ast.Name) and
                        (module, fn, node.func.attr, operand.id) in PRIVATE_DESCRIPTOR_SITES)
                    if (isinstance(base, ast.Name) and
                            base.id in os_aliases and
                            node.func.attr in {"write", "fdopen"} and
                            not (module == "daemon" and
                                 fn == "_log_diagnostic") and not git_pipe_write and
                            not snapshot_file_write and not private_descriptor):
                        violations.append((module, node.lineno,
                                           "raw os sink"))
                    if (isinstance(base, ast.Name) and
                            base.id in direct_sys_sinks and
                            node.func.attr == "write"):
                        violations.append((module, node.lineno,
                                           "raw sys sink"))
                    if (node.func.attr == "attrgetter" and node.args and
                            isinstance(node.args[0], ast.Constant) and
                            node.args[0].value in FORBIDDEN_ATTRS):
                        violations.append((module, node.lineno,
                                           "reflective attrgetter"))
                if isinstance(node.func, ast.Name) and node.func.id == "getattr":
                    if len(node.args) < 2 or not isinstance(node.args[1], ast.Constant):
                        violations.append((module, node.lineno,
                                           "dynamic getattr"))
                    elif node.args[1].value in FORBIDDEN_ATTRS:
                        violations.append((module, node.lineno,
                                           "reflective getattr"))
                call_name = None
                if isinstance(node.func, ast.Name):
                    call_name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    call_name = node.func.attr
                if call_name in {"render", "emit"}:
                    key_index = 1 if call_name == "emit" else 0
                    internal_dispatch = (module in {"strings", "errors"})
                    address_render = (isinstance(node.func, ast.Attribute) and
                                      node.func.attr == "render" and
                                      isinstance(node.func.value, ast.Name) and
                                      node.func.value.id == "addresses")
                    slips_family = (call_name == "render" and node.args and
                                    _slips_family_key(module, fn, node.args[0]))
                    report_render = (
                        module == "store_migrate" and fn == "_publish_report" and
                        call_name == "render" and not node.args and not node.keywords and
                        isinstance(node.func, ast.Attribute) and
                        isinstance(node.func.value, ast.Name) and node.func.value.id == "report")
                    if (not internal_dispatch and not address_render and not slips_family and
                            not report_render and
                            (len(node.args) <= key_index or
                            not isinstance(node.args[key_index], ast.Constant) or
                            not isinstance(node.args[key_index].value, str) or
                            node.args[key_index].value not in strings.INVENTORY)):
                        violations.append((module, node.lineno,
                                           "non-inventory emission key"))
            if isinstance(node, ast.Attribute):
                if (module == "seal_wiring" and isinstance(node.value, ast.Name) and
                        node.value.id == "subprocess"):
                    parent = parents.get(node)
                    if tmutil_site and node.attr == "Popen" and isinstance(parent, ast.Call) and parent.func is node:
                        seal_launches += 1
                        if seal_launches > 1:
                            violations.append((module, node.lineno, "second tmutil launch site"))
                    elif not (tmutil_site and node.attr in {"PIPE", "DEVNULL"}):
                        violations.append((module, node.lineno, "subprocess outside tmutil launch site"))
                if (module == "rules" and isinstance(node.value, ast.Name) and
                        node.value.id == "subprocess" and
                        node.attr not in {"Popen", "PIPE", "DEVNULL"}):
                    violations.append((module, node.lineno,
                                       "forbidden subprocess attribute"))
                if (module == "rules" and isinstance(node.value, ast.Name) and
                        node.value.id == "subprocess" and node.attr == "Popen"):
                    parent = parents.get(node)
                    if not ((isinstance(parent, ast.Call) and parent.func is node) or
                            (isinstance(parent, ast.arg) and parent.annotation is node) or
                            (isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and
                             parent.returns is node)):
                        violations.append((module, node.lineno,
                                           "indirect Popen reference"))
                if node.attr in FORBIDDEN_ATTRS:
                    violations.append((module, node.lineno,
                                       "reflective attribute"))
                if (isinstance(node.value, ast.Name) and
                        node.value.id in sys_aliases and
                        node.attr in SINK_ATTRS and
                        not ((module == "strings" and
                              fn in {"_make_emitter", "emit"}) or
                             (module == "cli" and fn == "cmd_show") or
                             (module == "adt_cli" and fn == "read_command") or
                             (module == "act_cli" and fn == "_write_result" and
                              parents.get(owner) is tree and
                              node.attr in {"stdout", "__stdout__"}))):
                    violations.append((module, node.lineno, "raw sys sink"))
    return violations


class TestGate(unittest.TestCase):
    def test_authority_act_prompt_void_words(self):
        for key, words in (
            ("authority-act-not-bound", "the branch was not bound"),
            ("authority-act-not-bound-notice", "the branch was not bound and a notice was raised"),
            ("authority-act-outcome-unknown", "the outcome is not yet known"),
        ):
            with self.subTest(key=key):
                self.assertEqual(strings.render(key), words)

    @classmethod
    def production_paths(cls):
        package = os.path.dirname(os.path.dirname(__file__))
        paths = [os.path.join(package, name) for name in os.listdir(package)
                 if name.endswith(".py")]
        queue = Path(package) / "operator_queue"
        paths.extend(str(path) for path in sorted(queue.glob("*.py")))
        paths.append(os.path.join(os.path.dirname(package), "relay"))
        return paths

    def test_strings_gate_allows_one_launch_site(self):
        launch = 'import subprocess\ndef _spawn_tmutil(argv): return subprocess.Popen(argv)\n'
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'seal_wiring.py'
            path.write_text(launch)
            self.assertEqual(gate_violations([str(path)]), [])
            other = Path(temporary) / 'unrelated.py'
            other.write_text(launch)
            self.assertTrue(gate_violations([str(other)]))
            for source in (
                launch.replace('subprocess.Popen', 'subprocess.run'),
                launch + 'class TmutilCustody:\n    def close(self): subprocess.Popen([])\n',
                launch + 'class TmutilCustody:\n    def close(self): _spawn_tmutil([])\n',
                launch + 'runner = _spawn_tmutil\n',
                launch.replace('_spawn_tmutil', 'another_function'),
                launch.replace('subprocess.Popen(argv)', '(subprocess.Popen(argv), subprocess.Popen(argv))'),
                launch.replace('import subprocess', 'import subprocess as sp').replace('subprocess.Popen', 'sp.run'),
                'from subprocess import run\ndef _spawn_tmutil(argv): return run(argv)\n',
                launch.replace('subprocess.Popen(argv)', 'subprocess.Popen'),
            ):
                with self.subTest(source=source):
                    path.write_text(source)
                    self.assertTrue(gate_violations([str(path)]))

    def test_rules_forbids_alternate_launch_imports(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'rules.py'
            for source in ("__import__('subprocess')", "import builtins; builtins.__import__('pty')",
                           "from builtins import __import__",
                           "from builtins import __import__ as load; load('subprocess').Popen(['sh', '-c', 'true'])",
                           "import asyncio", "from asyncio import subprocess",
                           "import pty", "import multiprocessing"):
                with self.subTest(source=source):
                    path.write_text(source)
                    self.assertTrue(gate_violations([str(path)]))
            path.write_text('import selectors')
            self.assertEqual([], gate_violations([str(path)]))

    def test_address_render_is_not_an_emission(self):
        # Breaks: address tokens treated as inventory text, or unrelated sinks exempted.
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "probe.py"
            path.write_text('addresses.render(addresses.Address(team="t", role="r"))')
            self.assertEqual(gate_violations([str(path)]), [])
            for source, line in (("strings.render(key)", 1),
                                 ("other.render(a)", 1),
                                 ("addresses.emit(None, a)", 1),
                                 ("from relay_engine.addresses import render\nrender(a)", 2)):
                with self.subTest(source=source):
                    path.write_text(source)
                    self.assertEqual(gate_violations([str(path)]),
                                     [("probe", line, "non-inventory emission key")])

    def test_slips_render_key_allowance_is_site_and_stem_bound(self):
        cases = (
            ("slips", "unavailable_words", "'authority-unavailable-' + code + '-' + part", False),
            ("slips", "session_not_current_words", "'authority-not-current-' + code + '-' + part", False),
            ("slips", "unavailable_words", "stem + part", True),
            ("slips", "session_not_current_words", "stem + part", True),
            ("probe", "unavailable_words", "'authority-unavailable-' + code + '-' + part", True),
            ("slips", "other", "'authority-unavailable-' + code + '-' + part", True),
            ("slips", "unavailable_words", "'authority-not-current-' + code + '-' + part", True),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for module, function, key, refused in cases:
                with self.subTest(module=module, function=function, key=key):
                    path = Path(temporary) / (module + ".py")
                    path.write_text(f"def {function}():\n    return strings.render({key})\n",
                                    encoding="utf-8")
                    expected = [(module, 2, "non-inventory emission key")] if refused else []
                    self.assertEqual(gate_violations([path]), expected)

    def test_report_render_allowance_is_site_bound(self):
        cases = (
            ("store_migrate", "_publish_report", "report.render()", False),
            ("store_migrate", "other", "report.render()", True),
            ("probe", "_publish_report", "report.render()", True),
            ("store_migrate", "_publish_report", "report.render(key)", True),
            ("store_migrate", "_publish_report", "report.render(key=value)", True),
            ("store_migrate", "_publish_report", "other.render()", True),
            ("store_migrate", "_publish_report", "strings.render(key)", True),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for module, function, call, refused in cases:
                with self.subTest(module=module, function=function, call=call):
                    path = Path(temporary) / (module + ".py")
                    path.write_text(f"def {function}():\n    return {call}\n",
                                    encoding="utf-8")
                    expected = [(module, 2, "non-inventory emission key")] if refused else []
                    self.assertEqual(gate_violations([path]), expected)

    def test_private_descriptor_sites_are_exact(self):
        self.assertIn("PRIVATE_DESCRIPTOR_SITES", globals())
        self.assertEqual(PRIVATE_DESCRIPTOR_SITES, {
            ('api_service', '_read_idle_receipt', 'fdopen', 'fd'),
            ('api_service', '_write_private_frame', 'fdopen', 'fd'),
            ('api_service', '_write_private_frame', 'write', 'fd'),
            ('api_service', '_publish_locator', 'fdopen', 'fd'),
            ('api_operator_bridge', '_publish', 'fdopen', 'descriptor'),
            ('api_writer', '_write_stop_record', 'fdopen', 'fd'),
            ('cli', '_append_diagnostic', 'write', 'fd'),
            ('owner_start', '_read_receipt', 'fdopen', 'fd'),
            ('owner_start', '_stage_receipt', 'fdopen', 'fd'),
            ('owner_start', '_run_child', 'fdopen', 'idle_read'),
            ('owner_start', '_run_child', 'fdopen', 'idle_write'),
            ('owner_start', '_run_child', 'fdopen', 'retire_read'),
            ('owner_start', '_run_child', 'fdopen', 'retire_write'),
            ('owner_start', '_run_isolated_child', 'fdopen', 'idle_read'),
            ('owner_start', '_run_isolated_child', 'fdopen', 'idle_write'),
            ('owner_start', '_run_isolated_child', 'fdopen', 'retire_read'),
            ('owner_start', '_run_isolated_child', 'fdopen', 'retire_write'),
            ('store_layout', '_read_frame', 'fdopen', 'fd'),
            ('store_layout', '_replace', 'fdopen', 'fd'),
            ('store_migrate', '_prepared_receipt', 'fdopen', 'file_fd'),
            ('serve_diagnostics', '_append', 'write', 'fd'),
            ('store_steps', '_marker_inventory', 'fdopen', 'fd'),
            ('store_steps', '_marker_preimage', 'fdopen', 'manifest_fd'),
        })

    def test_private_descriptor_allowance_keeps_other_raw_sinks_blocked(self):
        cases = (
            ("api_service", "_write_private_frame", "os.write(fd, b'x')", []),
            ("api_service", "_write_private_frame", "os.write(1, b'x')", ["raw os sink"]),
            ("api_service", "_write_private_frame", "os.fdopen(2, 'wb')", ["raw os sink"]),
            ("api_service", "_write_private_frame", "os.write(other_fd, b'x')", ["raw os sink"]),
            ("api_service", "another_function", "os.write(fd, b'x')", ["raw os sink"]),
            ("probe", "_write_private_frame", "os.write(fd, b'x')", ["raw os sink"]),
            ("api_service", "_write_private_frame", "sys.stdout.write('x')", ["raw sys sink"]),
            ("store_steps", "_marker_inventory", "os.fdopen(fd, 'rb')", []),
            ("store_steps", "_marker_inventory", "os.fdopen(1, 'rb')", ["raw os sink"]),
            ("store_steps", "another_function", "os.fdopen(fd, 'rb')", ["raw os sink"]),
            ("api_writer", "_write_stop_record", "os.fdopen(fd, 'w')", []),
            ("api_writer", "_write_stop_record", "os.fdopen(1, 'w')", ["raw os sink"]),
            ("api_writer", "another_function", "os.fdopen(fd, 'w')", ["raw os sink"]),
            ("probe", "_write_stop_record", "os.fdopen(fd, 'w')", ["raw os sink"]),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for module, function, call, violations in cases:
                with self.subTest(module=module, function=function, call=call):
                    path = Path(temporary) / (module + ".py")
                    path.write_text(f"def {function}():\n    {call}\n", encoding="utf-8")
                    self.assertEqual(gate_violations([path]), [
                        (module, 2, violation) for violation in violations
                    ])

    def test_client_diagnostic_rejects_other_descriptor(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "cli.py"
            path.write_text(
                "def _append_diagnostic():\n    os.write(other_fd, b'x')\n",
                encoding="utf-8")
            self.assertEqual(gate_violations([path]), [("cli", 2, "raw os sink")])

    def test_act_cli_stdout_allowance_is_site_bound(self):
        for function, stream, expected in (
            ("_write_result", "stdout", []),
            ("_write_result", "__stdout__", []),
            ("_write_result", "stderr", [("act_cli", 3, "raw sys sink")]),
            ("other", "stdout", [("act_cli", 3, "raw sys sink")]),
            ("other", "__stdout__", [("act_cli", 3, "raw sys sink")]),
            ("other", "stderr", [("act_cli", 3, "raw sys sink")]),
        ):
            with self.subTest(function=function, stream=stream), tempfile.TemporaryDirectory() as scratch:
                path = Path(scratch) / "act_cli.py"
                path.write_text(f"import sys\ndef {function}():\n    sys.{stream}.write('x')\n",
                                encoding="utf-8")
                self.assertEqual(gate_violations([path]), expected)

    def test_act_cli_rejects_from_sys_stdout_even_at_allowed_site(self):
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "act_cli.py"
            path.write_text("def _write_result():\n"
                            "    from sys import stdout as stream\n"
                            "    stream.write('x')\n", encoding="utf-8")
            self.assertEqual(gate_violations([path]), [("act_cli", 3, "raw sys sink")])

    def test_production_tree_uses_only_keyed_output(self):
        self.assertEqual(gate_violations(self.production_paths()), [])

    def test_engine_surface_has_no_storage_terms(self):
        self.assertEqual(storage_term_matches(), [])
        self.assertEqual(
            storage_term_matches(readme_text="sQlItE", inventory={}),
            [("README", "sQlItE")])
        probe_key = "test-storage-term-probe"
        strings.INVENTORY[probe_key] = "DaTaBaSe"
        try:
            self.assertEqual(storage_term_matches(),
                             [("inventory:" + probe_key, "DaTaBaSe")])
        finally:
            del strings.INVENTORY[probe_key]
        parser = cli.build_parser()
        subparsers = next(
            action for action in parser._actions
            if isinstance(action, argparse._SubParsersAction))
        probe = subparsers.add_parser(
            "synthetic-storage-probe", description="LeDgEr")
        probe.set_defaults(handler=lambda _args: 0)
        self.assertEqual(
            storage_term_matches(readme_text="", inventory={}, parser=parser),
            [("help:synthetic-storage-probe", "LeDgEr")])

    def test_storage_terms_in_root_help_are_detected(self):
        parser = cli.build_parser()
        subparsers = next(
            action for action in parser._actions
            if isinstance(action, argparse._SubParsersAction))
        subparsers.add_parser(
            "synthetic-root-storage-probe",
            help="sQlItE root sentinel")
        self.assertIn("sQlItE root sentinel", parser.format_help())
        self.assertEqual(
            storage_term_matches(readme_text="", inventory={}, parser=parser),
            [("help:<root>", "sQlItE")])

        root_only = argparse.ArgumentParser(
            epilog="DaTaBaSe root-only sentinel")
        self.assertEqual(
            storage_term_matches(
                readme_text="", inventory={}, parser=root_only),
            [("help:<root>", "DaTaBaSe")])

    def check_bad(self, source, needle):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "bad.py")
            with open(path, "w", encoding="utf-8") as f:
                f.write(source)
            self.assertTrue(any(needle in v[2]
                                for v in gate_violations([path])))

    def test_accidental_output_paths_are_detected(self):
        self.check_bad("import sys\nsys.__stdout__.write('x')\n",
                       "raw sys sink")
        self.check_bad("import os\nos.write(1, b'x')\n", "raw os sink")
        self.check_bad("print ('x')\n", "print call")
        self.check_bad("import logging\n", "forbidden import")
        self.check_bad("import subprocess\n", "forbidden import")

    def test_git_stream_allowances_are_site_bound(self):
        good = (
            "import os\nimport subprocess\n"
            "def _xroot_start_git(command, *, stdin, stdout, stderr):\n"
            "    return subprocess.Popen(command, stdin=stdin, stdout=stdout, stderr=stderr)\n"
            "def query():\n"
            "    return _xroot_start_git(['git'], stdin=subprocess.DEVNULL, "
            "stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)\n"
            "def _flush(self):\n"
            "    os.write(self._input, b'x')\n")
        controls = (
            (good + "subprocess.run(['git'])\n", "forbidden subprocess attribute"),
            (good + "from subprocess import Popen\n", "forbidden import subprocess"),
            (good + "subprocess.Popen(['git'])\n", "Popen outside Git seam"),
            (good.replace(", stderr=subprocess.DEVNULL", ""), "unrouted Git stderr"),
            (good.replace("stderr=subprocess.DEVNULL", "stderr=None"), "unrouted Git stderr"),
            (good.replace("stderr=stderr", "stderr=None"), "unforwarded Git stderr"),
            (good + "launcher = subprocess\n", "bare subprocess reference"),
            (good + "launch = subprocess.Popen\n", "indirect Popen reference"),
            (good.replace("os.write(self._input", "os.write(1"), "raw os sink"),
            (good.replace("def _flush(self):", "def elsewhere(self):"), "raw os sink"),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "rules.py")
            path.write_text(good)
            self.assertEqual(gate_violations([str(path)]), [])
            for source, expected in controls:
                with self.subTest(expected=expected, source=source):
                    path.write_text(source)
                    self.assertEqual([v[2] for v in gate_violations([str(path)])], [expected])

    def test_snapshot_write_allowance_is_site_bound(self):
        good = (
            "import os\n"
            "def write_snapshot(stream, view):\n"
            "    os.write(stream.fileno(), view)\n")
        controls = (
            ("queries", good.replace("stream.fileno()", "1")),
            ("queries", good.replace("stream.fileno()", "fd")),
            ("queries", good.replace("def write_snapshot(", "def write_other(")),
            ("submit", good),
            ("queries", good.replace("os.write(stream.fileno(), view)",
                                     "os.fdopen(stream.fileno())")),
            ("queries", good.replace("stream.fileno()", "other.fileno()")),
            ("queries", good.replace("stream.fileno()", "stream.flush()")),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "queries.py")
            path.write_text(good)
            self.assertEqual(gate_violations([str(path)]), [])
            for module, source in controls:
                with self.subTest(module=module, source=source):
                    path = Path(directory, module + ".py")
                    path.write_text(source)
                    self.assertEqual([v[2] for v in gate_violations([str(path)])],
                                     ["raw os sink"])

    def test_function_reflection_is_detected(self):
        self.check_bad("from relay_engine import strings\nx = strings.emit.__closure__\n",
                       "reflective attribute")
        self.check_bad("import inspect\n", "forbidden import")

    def test_dynamic_getattr_closure_banned(self):
        self.check_bad("from relay_engine import strings\nx = getattr(strings.emit, '__closure__')\n",
                       "reflective getattr")
        self.check_bad("from relay_engine import strings\nx = getattr(strings.emit, name)\n",
                       "dynamic getattr")

    def test_object_getattribute_banned(self):
        self.check_bad("from relay_engine import strings\nx = object.__getattribute__(strings.emit, '__closure__')\n",
                       "reflective attribute")

    def test_bound_getattribute_and_attrgetter_banned(self):
        self.check_bad("from relay_engine import strings\nx = strings.emit.__getattribute__('__closure__')\n",
                       "reflective attribute")
        self.check_bad("import operator\nfrom relay_engine import strings\nx = operator.attrgetter('__closure__')(strings.emit)\n",
                       "reflective attrgetter")

    def test_import_alias_sink_forms_banned(self):
        self.check_bad("import sys as s\ns.stdout.write('x')\n",
                       "raw sys sink")
        self.check_bad("from sys import stdout as out\nout.write('x')\n",
                       "raw sys sink")
        self.check_bad("import os as operating\noperating.write(1, b'x')\n",
                       "raw os sink")

    def test_fresh_factory_invocation_raises(self):
        with self.assertRaises(RuntimeError):
            strings._make_emitter()

    def test_emit_selector_is_positional(self):
        with self.subTest(case="template key"):
            out = io.StringIO()
            with redirect_stdout(out):
                strings.emit("stdout", "adt-read-field", key="subject", value="example")
            self.assertEqual(out.getvalue(), "subject: example\n")
        # The existing zero-field row is valid on both baseline and staged
        # trees. Only Python binding can refuse these calls with TypeError.
        with self.subTest(case="stream selector by name"), redirect_stdout(io.StringIO()):
            with self.assertRaises(TypeError):
                strings.emit(stream_name="stdout", key="unexpected-error")
        with self.subTest(case="inventory selector by name"), redirect_stdout(io.StringIO()):
            with self.assertRaises(TypeError):
                strings.emit("stdout", key="unexpected-error")

    def test_emit_verbatim_single_reference(self):
        refs = []
        for path in self.production_paths():
            with open(path, encoding="utf-8") as source:
                tree = ast.parse(source.read())
            for node in ast.walk(tree):
                if (isinstance(node, ast.Attribute) and
                        node.attr == "emit_verbatim"):
                    refs.append(path)
        root = os.path.dirname(os.path.dirname(__file__))
        self.assertEqual(sorted(refs), sorted(os.path.join(root, name)
                                             for name in ("cli.py", "adt_cli.py")))

    @staticmethod
    def diagnostic_sink_bindings(source, module, filename="<source>"):
        """Every binding of a diagnostic sink in one module's source, by module and function.

        A call to set_diagnostic_sink, by attribute or bare name, counts unless its one
        argument is the constant None; an import of set_diagnostic_sink under another name
        counts as a binding of its own, since the scan could not follow it.
        """
        tree = ast.parse(source, filename=filename)
        parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node):
                parents[child] = node

        def owner_of(node):
            owner = node
            while owner in parents:
                owner = parents[owner]
                if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return owner.name
            return "<module>"

        bindings = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "set_diagnostic_sink" and alias.asname not in (None, alias.name):
                        bindings.append((module, "import as " + alias.asname))
                continue
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (func.attr if isinstance(func, ast.Attribute) else
                    func.id if isinstance(func, ast.Name) else None)
            if name != "set_diagnostic_sink":
                continue
            unbinds = (len(node.args) == 1 and not node.keywords and
                       isinstance(node.args[0], ast.Constant) and node.args[0].value is None)
            if not unbinds:
                bindings.append((module, owner_of(node)))
        return bindings

    ADMITTED_SINK_BINDINGS = (("adt_cli", "main"), ("daemon", "start"))

    @classmethod
    def sink_scan_paths(cls):
        """The production files plus tools/adt, which runs the owner start.

        tools/adt is not in production_paths, since it may launch processes.
        """
        package = os.path.dirname(os.path.dirname(__file__))
        return cls.production_paths() + [os.path.join(os.path.dirname(package), "adt")]

    @classmethod
    def sink_bindings_in(cls, paths, read):
        bindings = []
        for path in paths:
            module = os.path.splitext(os.path.basename(path))[0]
            bindings.extend(cls.diagnostic_sink_bindings(read(path), module, path))
        return bindings

    @classmethod
    def sink_binding_violations(cls, bindings):
        """Each binding outside the two admitted sites, then each admitted site that is missing."""
        found = sorted(bindings)
        extra = [site for site in found if site not in cls.ADMITTED_SINK_BINDINGS]
        missing = [("missing",) + site for site in cls.ADMITTED_SINK_BINDINGS if site not in found]
        return extra + missing

    @staticmethod
    def read_source(path):
        with open(path, encoding="utf-8") as source:
            return source.read()

    def test_diagnostic_sink_binding_site_is_unique(self):
        bindings = self.sink_bindings_in(self.sink_scan_paths(), self.read_source)
        self.assertEqual(self.sink_binding_violations(bindings), [])
        self.assertEqual(sorted(bindings), sorted(self.ADMITTED_SINK_BINDINGS))

    def test_diagnostic_sink_scan_refuses_a_planted_third_binding(self):
        real = self.sink_bindings_in(self.sink_scan_paths(), self.read_source)
        planted = {
            "attribute, another sink name": (
                "from relay_engine import strings\n"
                "def start():\n    strings.set_diagnostic_sink(record_everything)\n",
                [("planted", "start")]),
            "bare name": (
                "from relay_engine.strings import set_diagnostic_sink\n"
                "def run():\n    set_diagnostic_sink(lambda error: None)\n",
                [("planted", "run")]),
            "alias import": (
                "from relay_engine.strings import set_diagnostic_sink as bind\n",
                [("planted", "import as bind")]),
            "unbind only": (
                "from relay_engine import strings\n"
                "def stop():\n    strings.set_diagnostic_sink(None)\n",
                []),
        }
        for case, (source, expected) in planted.items():
            with self.subTest(case=case):
                found = self.diagnostic_sink_bindings(source, "planted")
                self.assertEqual(found, expected)
                self.assertEqual(self.sink_binding_violations(real + found), expected)
        with self.subTest(case="a lost admitted site"):
            self.assertEqual(self.sink_binding_violations([("daemon", "start")]),
                             [("missing", "adt_cli", "main")])

    def test_diagnostic_sink_scan_reads_the_owner_start_tool(self):
        paths = self.sink_scan_paths()
        adt = [path for path in paths if os.path.basename(path) == "adt"]
        self.assertEqual(len(adt), 1)
        self.assertTrue(os.path.isfile(adt[0]))
        planted = ("from relay_engine import serve_diagnostics, strings\n"
                   "def _run_selected_owner(root):\n"
                   "    strings.set_diagnostic_sink(serve_diagnostics.ServeSink(root))\n")

        def read(path):
            return planted if path == adt[0] else self.read_source(path)

        self.assertEqual(self.sink_binding_violations(self.sink_bindings_in(paths, read)),
                         [("adt", "_run_selected_owner")])


class TestEngineRootOutputInventory(unittest.TestCase):
    def test_sweep_summary_renders_the_locked_output_contract(self):
        self.assertEqual(
            strings.render("engine-root-sweep-summary", count=7,
                           mode="read-only record"),
            "engine-root sweep: 7 record-known relays not re-judged; "
            "context source: read-only record",
        )

    def test_sweep_summary_rejects_non_digit_count(self):
        for count in ("7", -1, True):
            with self.subTest(count=repr(count)):
                with self.assertRaises(ValueError):
                    strings.render("engine-root-sweep-summary", count=count,
                                   mode="daemon")

    def test_sweep_summary_rejects_unknown_context_source(self):
        with self.assertRaises(ValueError):
            strings.render("engine-root-sweep-summary", count=0,
                           mode="direct record")

    def test_engine_root_enum_validators_reject_unhashable_values(self):
        cases = (
            ("engine-root-sweep-summary", {"count": 0, "mode": []}),
            ("engine-root-record-integrity",
             {"cause": [], "path": "lane/relay.md"}),
            ("engine-root-outside-the-record",
             {"cause": {}, "path": "lane/stray"}),
        )
        for key, params in cases:
            with self.subTest(key=key, params=params):
                with self.assertRaises(ValueError):
                    strings.render(key, **params)

    def test_record_integrity_findings_render_only_known_causes_and_paths(self):
        causes = ("missing", "non-regular", "symlinked", "unreadable",
                  "digest-mismatch")
        for cause in causes:
            with self.subTest(cause=cause):
                self.assertEqual(
                    strings.render("engine-root-record-integrity",
                                   cause=cause, path="lane/relay.md"),
                    "record-integrity: %s: lane/relay.md" % cause,
                )
        for cause in ("foreign entry", "modified", ""):
            with self.subTest(invalid_cause=cause):
                with self.assertRaises(ValueError):
                    strings.render("engine-root-record-integrity",
                                   cause=cause, path="lane/relay.md")
        with self.assertRaises(ValueError):
            strings.render("engine-root-record-integrity", cause="missing",
                           path="../raw-path")

    def test_outside_record_findings_render_only_known_causes_and_paths(self):
        causes = ("foreign entry", "unexpected directory",
                  "symlinked component", "non-directory ancestor",
                  "root escape")
        for cause in causes:
            with self.subTest(cause=cause):
                self.assertEqual(
                    strings.render("engine-root-outside-the-record",
                                   cause=cause, path="lane/stray"),
                    "outside-the-record: %s: lane/stray" % cause,
                )
        for cause in ("missing", "directory", ""):
            with self.subTest(invalid_cause=cause):
                with self.assertRaises(ValueError):
                    strings.render("engine-root-outside-the-record",
                                   cause=cause, path="lane/stray")
        with self.assertRaises(ValueError):
            strings.render("engine-root-outside-the-record",
                           cause="foreign entry", path="/raw-path")


if __name__ == "__main__":
    unittest.main()
