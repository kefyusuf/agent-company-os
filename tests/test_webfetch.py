"""WebFetch provider contract tests (#55) against an isolated loopback fake.

ZERO external network: a stdlib http.server on 127.0.0.1 records method
and headers, so tests can prove GET-only, credential absence, response
bounds and honest unknown semantics without any real provider.
"""

import hashlib
import json
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from company_os.operations import ExternalOperationManager
from company_os.policy_store import SQLitePolicyResolver
from company_os.store import Store
from company_os.transport import ExternalAdapter
from company_os.webfetch import SmokeAuthorization, WebFetchConfig, WebFetchProvider

BODY = b'<html><body>fixed public page</body></html>'
MARKER = b'RAW-FETCH-BODY-MARKER'


class _FetchHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        server.requests.append(
            {
                'method': 'GET',
                'path': self.path,
                'authorization': self.headers.get('Authorization'),
                'idempotency_key': self.headers.get('Idempotency-Key'),
            }
        )
        behavior = server.behaviors.get(self.path, 'ok')
        if behavior == 'redirect':
            self.send_response(302)
            self.send_header('Location', '/elsewhere')
            self.end_headers()
            return
        if behavior == 'error404':
            body = MARKER
            self.send_response(404)
            self.send_header('Content-Type', 'text/plain')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if behavior == 'error500':
            self.send_response(500)
            self.end_headers()
            return
        body = MARKER if behavior == 'big' else BODY
        content_type = 'application/octet-stream' if behavior == 'binary' else 'text/html; charset=utf-8'
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _FetchServer:
    def __init__(self):
        self.behaviors = {}
        self.requests = []
        self._server = ThreadingHTTPServer(('127.0.0.1', 0), _FetchHandler)
        self._server.behaviors = self.behaviors
        self._server.requests = self.requests
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def url(self, path):
        return f'http://127.0.0.1:{self.port}{path}'

    def stop(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)


class WebFetchProviderTests(unittest.TestCase):
    def setUp(self):
        self.server = _FetchServer()

    def tearDown(self):
        self.server.stop()

    def provider(self, path='/page', **overrides):
        config = WebFetchConfig(url=self.server.url(path), **overrides)
        return WebFetchProvider(config)

    def test_protocol_conformance_and_get_only_without_credentials(self):
        provider = self.provider()
        self.assertIsInstance(provider, ExternalAdapter)
        result = provider.fetch()
        self.assertEqual(result.outcome, 'succeeded')
        self.assertTrue(result.fetched)
        self.assertTrue(result.verified)
        self.assertEqual(result.content, BODY)
        self.assertEqual(result.content_sha256, 'sha256:' + hashlib.sha256(BODY).hexdigest())
        self.assertEqual(len(self.server.requests), 1)
        request = self.server.requests[0]
        self.assertEqual(request['method'], 'GET')
        self.assertIsNone(request['authorization'])
        self.assertIsNone(request['idempotency_key'])

    def test_config_rejects_userinfo_and_plain_http_public_urls(self):
        with self.assertRaises(ValueError):
            WebFetchConfig(url='https://user:pass@example.com/page')
        with self.assertRaises(ValueError):
            WebFetchConfig(url='http://example.com/page')

    def test_unsupported_content_type_is_definitive_failure(self):
        self.server.behaviors['/page'] = 'binary'
        result = self.provider().fetch()
        self.assertEqual(result.outcome, 'failed')
        self.assertFalse(result.fetched)
        # Body was bounded and hashed (verified read), but not usable.
        self.assertTrue(result.verified)
        self.assertIsNotNone(result.content_sha256)

    def test_oversize_body_fails_closed(self):
        self.server.behaviors['/page'] = 'big'
        result = self.provider(max_bytes=8).fetch()
        self.assertEqual(result.outcome, 'failed')
        self.assertFalse(result.verified)
        self.assertIsNone(result.content)

    def test_redirect_and_5xx_are_unknown_not_success(self):
        self.server.behaviors['/page'] = 'redirect'
        self.assertEqual(self.provider().fetch().outcome, 'unknown')
        self.server.behaviors['/page'] = 'error500'
        self.assertEqual(self.provider().fetch().outcome, 'unknown')

    def test_404_is_failed(self):
        self.server.behaviors['/page'] = 'error404'
        result = self.provider().fetch()
        self.assertEqual(result.outcome, 'failed')
        self.assertEqual(result.status_code, 404)

    def test_dispatch_retains_only_digest_provenance(self):
        provider = self.provider()
        call = provider.dispatch(
            {
                'action': 'webfetch.fetch',
                'attempt_id': 'ATT-W1',
                'resource_id': 'external:page',
                'payload_digest': 'sha256:x',
                'transport_key': provider.transport_key('ATT-W1'),
            }
        )
        self.assertEqual(call['outcome'], 'succeeded')
        self.assertTrue(call['evidence_ref'].startswith('webfetch:sha256:'))
        status = provider.status_for_transport('IDEM-ATT-W1')
        self.assertEqual(status['outcome'], 'succeeded')
        with self.assertRaises(ValueError):
            provider.dispatch({'action': 'external.publish', 'transport_key': 'IDEM-X'})

    def test_ledger_end_to_end_stores_no_raw_body(self):
        tmp = tempfile.TemporaryDirectory()
        store = Store(Path(tmp.name) / 'webfetch.db', fixture_bootstrap=True)
        try:
            actor = store.bootstrap('C', [('P', 'core.ceo@1', None, 'AGT', 'APT')])
            SQLitePolicyResolver(store)
            self.server.behaviors['/page'] = 'big'
            provider = self.provider(max_bytes=10_000)
            manager = ExternalOperationManager(store, provider)
            info = {
                'intent': 'sha256:intent',
                'policy_version': 'pol@1',
                'rule_digest': 'digest',
                'approval_id': None,
                'reserved_cost_units': 0,
            }
            payload = {
                'attempt_id': 'ATT-W9',
                'target_action': 'webfetch.fetch',
                'target_resource': 'external:page',
                'target_payload': {'url': self.server.url('/page')},
            }
            with store.tx():
                manager.authorize_dispatch(actor, payload, info, 'k-w9')
            call = manager.execute_effect(actor, payload, info)
            with store.tx():
                settled = manager.settle_dispatch(actor, payload, call, 'k-w9')
            self.assertEqual(settled['state'], 'succeeded')
            row = store.db.execute(
                "SELECT evidence_ref FROM operation_attempts WHERE company_id='C' AND id='ATT-W9'"
            ).fetchone()
            self.assertTrue(row[0].startswith('webfetch:sha256:'))
            # The raw body marker must not appear anywhere in the ledger:
            # attempts, transitions or audit payloads.
            for table in ('operation_attempts', 'audit_events'):
                dumped = json.dumps(
                    [dict(r) for r in store.db.execute(f'SELECT * FROM {table}')],  # noqa: S608 - table from a fixed literal tuple
                    default=str,
                )
                self.assertNotIn(MARKER.decode(), dumped, table)
        finally:
            store.close()
            tmp.cleanup()

    def test_smoke_authorization_bounds_expiry_and_revocation(self):
        url = self.server.url('/page')
        auth = SmokeAuthorization(
            target_url=url,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            max_fetches=1,
        )
        provider = WebFetchProvider(WebFetchConfig(url=url), smoke_authorization=auth)
        self.assertTrue(provider.fetch().fetched)
        with self.assertRaises(ValueError):
            provider.fetch()
        self.assertEqual(len(self.server.requests), 1)

        auth2 = SmokeAuthorization(
            target_url=url,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            max_fetches=3,
        )
        provider2 = WebFetchProvider(WebFetchConfig(url=url), smoke_authorization=auth2)
        auth2.revoke()
        with self.assertRaises(ValueError):
            provider2.fetch()
        self.assertEqual(len(self.server.requests), 1)

        expired = SmokeAuthorization(
            target_url=url,
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
            max_fetches=3,
        )
        provider3 = WebFetchProvider(WebFetchConfig(url=url), smoke_authorization=expired)
        with self.assertRaises(ValueError):
            provider3.preflight('webfetch.fetch')
        self.assertEqual(len(self.server.requests), 1)


if __name__ == '__main__':
    unittest.main()
