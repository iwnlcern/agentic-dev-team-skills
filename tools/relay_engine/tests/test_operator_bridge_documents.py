"""PR P document routing and start-time snapshot behavior."""
from contextlib import closing
from http.client import HTTPConnection
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from relay_engine import api_operator_bridge, api_service, lifecycle_paths, store_layout, version
from relay_engine.tests import test_api_service as fixture


DOCUMENTS = {
    '/': ('index.html', 'text/html; charset=utf-8'),
    '/page.js': ('page.js', 'text/javascript; charset=utf-8'),
    '/page.css': ('page.css', 'text/css; charset=utf-8'),
}


class DocumentFixture:
    start = fixture.ApiServiceTests.start

    def setUp(self):
        fixture.ApiServiceTests.setUp(self)
        self.service.bridge_port = 0
        self.service._notifier_mode = 'off'
        self.page = self.base / 'console_page'
        self.page.mkdir()
        self.original = {}
        for filename, _ in DOCUMENTS.values():
            self.original[filename] = b'start fixture: ' + filename.encode()
            (self.page / filename).write_bytes(self.original[filename])
        self.enterContext(patch.object(api_operator_bridge, '_PAGE_DIRECTORY', self.page))

    def start_page(self):
        _, ready = self.start()
        self.origin = ready['bridge_origin']

    def request(self, method, path, headers=None):
        with closing(HTTPConnection(urlsplit(self.origin).netloc, timeout=3)) as conn:
            conn.request(method, path, headers=headers or {})
            with conn.getresponse() as response:
                return response.status, dict(response.getheaders()), response.read()


class OperatorBridgeDocumentsTests(DocumentFixture, unittest.TestCase):
    def test_page_documents_served(self):
        self.start_page()
        for path, (filename, content_type) in DOCUMENTS.items():
            with self.subTest(path=path):
                status, headers, body = self.request('GET', path, {'Sec-Fetch-Site': 'cross-site'})
                self.assertEqual((status, headers.get('Content-Type'), body),
                                 (200, content_type, self.original[filename]))
                self.assertEqual(self.request('GET', path, {'Origin': self.origin})[0], 200)
                for header, value in (('Host', 'other.invalid'), ('Origin', 'http://other.invalid')):
                    with self.subTest(header=header):
                        status, _, body = self.request('GET', path, {header: value})
                        self.assertEqual((status, body), (403, b'{"error":"refused"}'))
        for method, path in (('GET', '/favicon.ico'), ('HEAD', '/'), ('POST', '/')):
            with self.subTest(method=method, path=path):
                count = self.service._bridge.status().get('route', 0)
                self.assertEqual(self.request(method, path)[0], 403)
                self.assertEqual(self.service._bridge.status().get('route', 0), count + 1)

    def test_page_files_read_once(self):
        runtime = Path(lifecycle_paths.runtime_dir(
            self.admitted.idle.store, platform=sys.platform, environ=os.environ, home=str(self.home)))
        ready = runtime / 'ready.json'
        open_file = os.open
        for filename, _ in DOCUMENTS.values():
            target = self.page / filename
            for fault in ('missing', 'unreadable', 'directory'):
                with self.subTest(filename=filename, fault=fault):
                    if fault != 'unreadable':
                        target.unlink()
                    if fault == 'directory':
                        target.mkdir()

                    def open_at_start(path, *args, **kwargs):
                        if fault == 'unreadable' and Path(path) == target:
                            raise PermissionError(str(target))
                        return open_file(path, *args, **kwargs)

                    try:
                        with (patch.object(api_operator_bridge.os, 'open', side_effect=open_at_start),
                              patch.object(version, 'fingerprint',
                                           side_effect=version.FingerprintError('missing-member')) as fingerprint):
                            try:
                                self.service.start()
                            except version.FingerprintError:
                                self.fail('fingerprint masked the page-specific startup refusal')
                            except api_service.ServiceStartRefused as refusal:
                                entry = f'relay_engine/console_page/{filename}'
                                self.assertEqual(refusal.reason, 'console_page_unavailable')
                                self.assertEqual(refusal.entry, entry)
                                self.assertEqual(str(refusal), f'console_page_unavailable: {entry}')
                            else:
                                self.fail('start did not refuse the unavailable page file')
                        fingerprint.assert_not_called()
                        self.assertIsNone(self.service.ready_path)
                        self.assertIsNone(self.service._bridge)
                        self.assertFalse(os.path.lexists(runtime))
                        self.assertFalse(os.path.lexists(ready))
                        with store_layout.IncumbentGuard.acquire(self.root):
                            pass
                    finally:
                        if fault == 'directory':
                            target.rmdir()
                        target.write_bytes(self.original[filename])
        self.assertEqual(str(api_service.ServiceStartRefused('bridge_port_unavailable')),
                         'bridge_port_unavailable')

        self.start_page()
        self.assertTrue(ready.is_file())
        for path, (filename, content_type) in DOCUMENTS.items():
            with self.subTest(path=path):
                (self.page / filename).write_bytes(b'changed while the service was running')
                for _ in range(2):
                    status, headers, body = self.request('GET', path)
                    self.assertEqual((status, headers.get('Content-Type'), body),
                                     (200, content_type, self.original[filename]))

    def test_large_page_file_is_served_byte_exact(self):
        expected = bytes(range(256)) * 4097
        (self.page / 'page.js').write_bytes(expected)
        self.start_page()
        status, headers, body = self.request('GET', '/page.js')
        self.assertEqual((status, headers.get('Content-Type'), body),
                         (200, 'text/javascript; charset=utf-8', expected))

    def test_bridge_rejects_non_roster_page_keys(self):
        with self.assertRaisesRegex(ValueError, '^invalid page file names$'):
            api_operator_bridge.OperatorBridge(
                port=0, run_id='run', store_id='store', clock_ms=lambda: 0,
                dispatch=None, supervisor_post=None,
                page_files={'index.html': b'', 'page.js': b'', 'extra.css': b''})

    def test_start_refusal_rejects_non_roster_entries(self):
        for reason, entry in (('bridge_port_unavailable', 'relay_engine/console_page/page.js'),
                              ('console_page_unavailable', '/foreign/page.js')):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, '^invalid page entry$'):
                api_service.ServiceStartRefused(reason, entry=entry)

    def test_no_bridge_does_not_load_page_files(self):
        self.service.bridge_port = None
        (self.page / 'index.html').unlink()
        ready, data = self.start()
        self.assertTrue(ready.is_file())
        self.assertNotIn('bridge_origin', data)
