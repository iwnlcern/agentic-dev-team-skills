"""Document responses use the same exact headers as other bridge responses."""
import unittest

from relay_engine.tests.test_operator_bridge_documents import DOCUMENTS, DocumentFixture


class OperatorBridgeListenerTests(DocumentFixture, unittest.TestCase):
    def test_response_headers(self):
        self.start_page()
        expected = {
            'Cache-Control': 'no-store',
            'Content-Security-Policy': (
                "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                "img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            ),
            'Referrer-Policy': 'no-referrer',
            'X-Frame-Options': 'DENY',
            'X-Content-Type-Options': 'nosniff',
            'Connection': 'close',
        }
        routes = [(path, 200) for path in DOCUMENTS] + [('/favicon.ico', 403)]
        for path, expected_status in routes:
            with self.subTest(path=path):
                status, headers, _ = self.request('GET', path)
                self.assertEqual(status, expected_status)
                self.assertEqual({name: headers.get(name) for name in expected}, expected)
                self.assertFalse(any(name.lower() == 'server' or
                                     name.lower().startswith('access-control-')
                                     for name in headers))
