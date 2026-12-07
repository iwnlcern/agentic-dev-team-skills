"""One seat command group, with exact local API arguments."""

from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import UUID

from relay_engine import api_client


class ProvisioningCliTests(unittest.TestCase):
    def test_one_seat_group(self):
        adt = Path(__file__).resolve().parents[2] / 'adt'
        result = subprocess.run([sys.executable, str(adt), 'seat', '--help'],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count('usage: adt seat '), 1)
        self.assertIn('issue', result.stdout)

    def test_issue_uses_one_uuid7_and_never_prints_key_material(self):
        from relay_engine.provisioning_cli import run_seat_issue
        address = 'platform.reviewer@project'
        trace = []

        class Client:
            def call(self, op, args):
                trace.append((op, args))
                if op == 'session.resume':
                    return {'session_id': 'issuer-session'}
                return {'seat_address': address, 'key_path': '/private/key',
                        'boot_path': '/root with spaces/run.boot'}

            def close(self):
                trace.append(('closed', {}))

        env = {'ADT_KEY_FILE': '/private/input-key', 'ADT_SESSION_ID': 'issuer-session',
               'ADT_READY_FILE': '/private/ready'}
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, env, clear=True),
              patch.object(api_client, 'read_key_file', return_value=api_client.SeatKey('id', 'redacted-secret')),
              patch.object(api_client, 'read_ready_file', return_value=object()),
              patch.object(api_client.ApiClient, 'open', return_value=Client()),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            status = run_seat_issue([address, '--skill', 'adt-pair:pair-implementer', '--boot', 'relay'])
        self.assertEqual(status, 0, stderr.getvalue())
        self.assertEqual([operation for operation, _ in trace], ['session.resume', 'seat.issue', 'closed'])
        self.assertEqual(trace[0][1]['session_id'], 'issuer-session')
        request = trace[1][1].copy()
        key_id = request.pop('key_id')
        self.assertEqual(UUID(key_id).version, 7)
        self.assertEqual(str(UUID(key_id)), key_id)
        self.assertEqual(request, {'seat_address': address, 'skill': 'adt-pair:pair-implementer',
                                   'boot_relay_id': 'relay'})
        self.assertEqual(stdout.getvalue().splitlines(), [address + ' /root with spaces/run.boot'])
        self.assertNotIn('redacted-secret', stdout.getvalue() + stderr.getvalue())
