"""Pin the alpha engine launch and notification instructions."""

from pathlib import Path
import re
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
ROLES = (
    'pair-planner', 'pair-implementer', 'orchestrator-planner', 'orchestrator-reviewer',
    'domain-planner', 'domain-reviewer', 'master-planner', 'master-reviewer',
)
AGENT_LINE = 'Report a down or unanswering engine to the governing seat and never stop or restart it.'
L5 = (
    'If you run adt engine status, stop or start, or adt console open, at the very moment the engine is starting, '
    'it can once give a wrong answer or fail; run it again after the engine has started.'
)
COMMANDS = ('adt engine status', 'adt engine stop', 'adt engine start', 'adt console open')


def section(text, title):
    match = re.search(rf'^## {re.escape(title)}\n(.*?)(?=^## |\Z)', text, re.M | re.S)
    return None if match is None else match.group(1)


class TestAlphaEngine(unittest.TestCase):
    def test_running_engine_instructions(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        engine = section(readme, 'Running the engine')
        self.assertIsNotNone(engine, 'engine section is absent')
        self.assertIn('`adt engine run --store-root ROOT --project-id ID`', engine)
        self.assertIn('`--initialize --project-name NAME`', engine)
        install = '`adt operator install-check`'
        run = '`adt engine run --store-root ROOT --project-id ID`'
        self.assertTrue(install in engine and engine.index(install) < engine.index(run),
                        'one-time check must precede the first engine run')
        self.assertIn("Use your own password if the installation asks for one.", engine)
        self.assertIn("Your account must be an administrator.", engine)
        self.assertIn("Use your home folder's `.adt` directory for `ROOT`.", engine)
        for kind, reason in (
            ('passwordless', "sudo does not ask for a password"),
            ('not_permitted', "Your account is not allowed to run the kit's password check with sudo."),
            ('database unavailable', "The store's machine database could not be opened."),
        ):
            with self.subTest(refusal=kind):
                self.assertIn(reason, engine)
        interpreter = [part for part in re.split(r'(?m)^- ', engine) if 'Python' in part]
        self.assertEqual(len(interpreter), 1, 'expected one unsafe interpreter refusal')
        self.assertNotIn('reported path', interpreter[0],
                         'unsafe interpreter must not require a reported path')
        self.assertNotIn('Use a Python installation', interpreter[0])
        self.assertIn('an account other than root', interpreter[0])
        self.assertIn('its first line cannot be read', interpreter[0])
        self.assertIn('`adt operator install-check`', interpreter[0])
        self.assertIn('`/opt/adt-operator/operator-check`', interpreter[0])
        for line in readme.splitlines():
            if 'E-VERSION-MISMATCH' in line:
                self.assertNotRegex(line, r'\bengine\b', 'legacy-only error must not name the engine')
        self.assertIn('Stopping the engine is the operator\'s own act.', engine)
        self.assertIn('This alpha has no start at login.', engine)
        self.assertIn("This alpha has no command that starts an engine for a store outside your home's .adt folder.", engine)
        self.assertIn('does not start a down engine', engine)
        for command in COMMANDS:
            with self.subTest(command=command):
                paragraphs = [p for p in engine.split('\n\n') if f'`{command}`' in p]
                self.assertEqual(len(paragraphs), 1)
                self.assertIn(L5, paragraphs[0], f'L5 missing at {command}')
        upgrade = section(readme, 'Upgrade')
        self.assertIn(
            "restart a root's seat sessions before restarting that root's daemon; "
            "a daemon on the newer kit refuses older seats with `E-VERSION-MISMATCH`",
            upgrade, 'the Upgrade line must name the daemon on the newer kit',
        )
        self.assertNotRegex(upgrade, r'(?i)\b2\.9\.7\s+(?:relay\s+)?daemon\b',
                            'Upgrade must not name the old 2.9.7 daemon')
        self.assertIn('`adt engine stop`', upgrade)
        self.assertIn('`adt engine run --store-root ROOT --project-id ID`', upgrade)
        self.assertTrue(all(L5 in p for p in upgrade.split('\n\n') if '`adt engine stop`' in p))
        for state in ('Running', 'Stopped', 'Down', 'Not answering', 'Busy'):
            self.assertIn(f'**{state}.**', engine)

    def test_role_contract_has_engine_instruction(self):
        for role in ROLES:
            with self.subTest(role=role):
                skill = (ROOT / 'skills' / role / 'SKILL.md').read_text(encoding='utf-8')
                self.assertIn(AGENT_LINE, section(skill, 'Role contract'))
        rulebook = (ROOT / 'shared' / 'protocol.md').read_text(encoding='utf-8')
        self.assertNotIn(AGENT_LINE, rulebook)

    def test_notifications_use_only_the_public_start(self):
        readme = (ROOT / 'README.md').read_text(encoding='utf-8')
        self.assertNotIn('adt engine serve', readme, 'README names the child serve command')
        self.assertNotIn('--terminal-notifier', readme, 'README names the child-only notifier option')
        self.assertRegex(readme, r'\*\*Desktop notifications are optional\.\*\*[^\n]+'
                                  r'`adt engine run [^`\n]+ --bridge-port PORT`')
        self.assertIn('`/usr/bin/osascript`', readme)
        self.assertIn('`/usr/bin/notify-send`', readme)

    def test_public_command_paths_parse(self):
        paths = (('engine', 'run'), ('engine', 'status'), ('engine', 'stop'),
                 ('engine', 'start'), ('console', 'open'), ('operator', 'install-check'))
        for path in paths:
            with self.subTest(command=path):
                result = subprocess.run([sys.executable, '-B', 'tools/adt', *path, '--help'],
                                        cwd=ROOT, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout)
