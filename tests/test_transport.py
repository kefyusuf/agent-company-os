"""M5.5 T-PR2: contract tests over a localhost fake provider.

Real HTTP over the loopback interface, ZERO external network (owner decision
#5): the fake provider is a stdlib http.server in a thread. Proves the
transport seam rules end to end: allowlist + scheme + credential denials are
pre-network (G-T6/G-T3), failure mapping follows the owner decisions (G-T5),
the Idempotency-Key is the T-PR1 transport identity (G-T4), redirects are
never followed (SSRF disposition 2026-11-27), secrets and raw provider
payloads never persist (G-T3/G-T7) and every outcome path audits (G-T9).
"""

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from company_os.operations import ExternalOperationManager, ScriptedExternalAdapter
from company_os.policy_store import SQLitePolicyResolver
from company_os.store import Actor, Store
from company_os.transport import ExternalAdapter, ExternalHttpTransport, _PinnedHTTPConnection, _PinnedHTTPSConnection

NOW = datetime.now(UTC)
RAW_BODY_MARKER = 'RAW-PROVIDER-PAYLOAD-MARKER'
SECRET = 's3cr3t-fixture-token'


class FakeProviderHandler(BaseHTTPRequestHandler):
    """Scriptable fake provider; behaviors are keyed by request path."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get('Content-Length', '0'))
        if length:
            self.rfile.read(length)
        server = self.server
        server.post_count += 1
        key = self.headers.get('Idempotency-Key')
        if key in server.records:
            # Idempotent replay: the provider already processed this key.
            self._respond(200, {'outcome': server.records[key]})
            return
        behavior = server.behaviors.get(self.path, 'ok')
        if behavior == 'timeout':
            # Hold the response until the test releases it: proves the
            # client-side timeout without a fixed wall-clock sleep.
            server.timeout_release.wait(timeout=10)
            server.records[key] = 'succeeded'
            server.settled[key] = 'succeeded'
            self._respond(200, {'outcome': 'succeeded'})
            return
        if behavior == 'redirect':
            self.send_response(302)
            self.send_header('Location', f'http://127.0.0.1:{server.other_port}/redirect-target')
            self.end_headers()
            return
        if behavior in ('error400', 'error401', 'error403', 'error404'):
            self._respond(int(behavior[5:]), {'error': RAW_BODY_MARKER})
            return
        if behavior == 'error429':
            self._respond(429, {'error': RAW_BODY_MARKER})
            return
        if behavior == 'error500':
            self._respond(500, {'error': RAW_BODY_MARKER})
            return
        if behavior == 'flaky':
            # The provider accepted and settled the call, but the response is
            # a 503 the ledger can only read as 'unknown' — the crash-window
            # analog over HTTP; a later status query settles it.
            server.records[key] = 'succeeded'
            server.settled[key] = 'succeeded'
            self._respond(503, {'error': RAW_BODY_MARKER})
            return
        server.records[key] = 'succeeded'
        server.settled[key] = 'succeeded'
        self._respond(200, {'outcome': 'succeeded'})

    def do_GET(self):
        server = self.server
        server.last_get_auth = self.headers.get('Authorization')
        get_behavior = server.get_behaviors.get(self.path)
        if get_behavior == 'non_dict':
            body = b'["not-an-object"]'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if get_behavior == 'oversized':
            body = b'{"outcome":"succeeded","pad":"' + (b'x' * 70000) + b'"}'
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        key = self.headers.get('X-Idempotency-Key')
        if key in server.settled:
            self._respond(200, {'outcome': server.settled[key]})
        else:
            self._respond(404, {'error': 'no record'})

    def _respond(self, code, payload):
        payload = dict(payload)
        payload['raw_marker'] = RAW_BODY_MARKER
        body = json.dumps(payload).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        req_id = self.server.custom_request_id or f'REQ-{self.server.post_count}'
        self.send_header('X-Request-Id', req_id)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeProviderServer:
    """Localhost-only fake provider; binds an ephemeral port on 127.0.0.1."""

    def __init__(self):
        self.behaviors: dict[str, str] = {}
        self.get_behaviors: dict[str, str] = {}
        self.records: dict[str, str] = {}
        self.settled: dict[str, str] = {}
        self._server = ThreadingHTTPServer(('127.0.0.1', 0), FakeProviderHandler)
        self._server.behaviors = self.behaviors
        self._server.get_behaviors = self.get_behaviors
        self._server.records = self.records
        self._server.settled = self.settled
        self._server.post_count = 0
        self._server.other_port = 0
        self._server.last_get_auth = None
        self._server.custom_request_id = None
        self.timeout_release = threading.Event()
        self._server.timeout_release = self.timeout_release
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def other_port(self) -> int:
        return self._server.other_port

    @other_port.setter
    def other_port(self, value: int) -> None:
        self._server.other_port = value

    @property
    def last_get_auth(self) -> str | None:
        return self._server.last_get_auth

    @property
    def custom_request_id(self) -> str | None:
        return self._server.custom_request_id

    @custom_request_id.setter
    def custom_request_id(self, value: str | None) -> None:
        self._server.custom_request_id = value

    @property
    def post_count(self) -> int:
        """Shared counter lives on the server object the handler mutates."""
        return self._server.post_count

    def url(self, behavior: str) -> str:
        return f'http://127.0.0.1:{self.port}/provider/{behavior}'

    def stop(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)


class TransportContractTests(unittest.TestCase):
    """Transport-level contract tests (no ledger, no network beyond loopback)."""

    def setUp(self):
        self.provider = FakeProviderServer()
        self.provider.other_port = 0
        self.transport = ExternalHttpTransport(
            endpoints={'external.publish': self.provider.url('publish')},
            allowed_origins={f'127.0.0.1:{self.provider.port}'},
            credential_resolver=lambda url: SECRET,
        )

    def tearDown(self):
        self.provider.stop()

    def _transport_key(self):
        return self.transport.transport_key('ATT-1')

    def test_protocol_conformance_scripted_and_http(self):
        self.assertIsInstance(self.transport, ExternalAdapter)
        self.assertIsInstance(ScriptedExternalAdapter(), ExternalAdapter)

    def test_idempotency_key_sent_and_derived_from_attempt(self):
        result = self.transport.dispatch(
            {
                'action': 'external.publish',
                'attempt_id': 'ATT-1',
                'resource_id': 'external:publish',
                'payload_digest': 'sha256:x',
                'transport_key': self._transport_key(),
            }
        )
        self.assertEqual(result['outcome'], 'succeeded')
        self.assertEqual(self.provider.records.get('IDEM-ATT-1'), 'succeeded')

    def test_duplicate_key_replays_recorded_outcome(self):
        attempt = {
            'action': 'external.publish',
            'attempt_id': 'ATT-1',
            'resource_id': 'external:publish',
            'payload_digest': 'sha256:x',
            'transport_key': self._transport_key(),
        }
        first = self.transport.dispatch(attempt)
        second = self.transport.dispatch(attempt)
        self.assertEqual(first['outcome'], 'succeeded')
        self.assertEqual(second['outcome'], 'succeeded')
        self.assertEqual(self.provider.post_count, 2)
        # Exactly one provider-side record per idempotency key: the
        # duplicate dispatch replayed instead of processing twice.
        self.assertEqual(len(self.provider.records), 1)

    def test_5xx_maps_unknown_then_status_settles(self):
        self.provider.behaviors['/provider/publish'] = 'error500'
        result = self.transport.dispatch(
            {
                'action': 'external.publish',
                'attempt_id': 'ATT-1',
                'resource_id': 'external:publish',
                'payload_digest': 'sha256:x',
                'transport_key': self._transport_key(),
            }
        )
        self.assertEqual(result['outcome'], 'unknown')
        status = self.transport.status_for_transport('IDEM-ATT-1')
        self.assertIsNotNone(status)
        self.assertEqual(status['outcome'], 'unknown')

    def test_flaky_503_records_settled_outcome_for_recovery(self):
        self.provider.behaviors['/provider/publish'] = 'flaky'
        result = self.transport.dispatch(
            {
                'action': 'external.publish',
                'attempt_id': 'ATT-1',
                'resource_id': 'external:publish',
                'payload_digest': 'sha256:x',
                'transport_key': self._transport_key(),
            }
        )
        self.assertEqual(result['outcome'], 'unknown')
        status = self.transport.status_for_transport('IDEM-ATT-1')
        self.assertEqual(status['outcome'], 'succeeded')

    def test_timeout_maps_unknown_and_provider_settles_later(self):
        self.provider.behaviors['/provider/publish'] = 'timeout'
        transport = ExternalHttpTransport(
            endpoints={'external.publish': self.provider.url('publish')},
            allowed_origins={f'127.0.0.1:{self.provider.port}'},
            credential_resolver=lambda url: SECRET,
            timeout_seconds=0.4,
        )
        started = time.monotonic()
        result = transport.dispatch(
            {
                'action': 'external.publish',
                'attempt_id': 'ATT-1',
                'resource_id': 'external:publish',
                'payload_digest': 'sha256:x',
                'transport_key': transport.transport_key('ATT-1'),
            }
        )
        elapsed = time.monotonic() - started
        self.assertEqual(result['outcome'], 'unknown')
        self.assertLess(elapsed, 1.5)
        self.provider.timeout_release.set()
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and 'IDEM-ATT-1' not in self.provider.settled:
            time.sleep(0.05)
        status = transport.status_for_transport('IDEM-ATT-1')
        self.assertEqual(status['outcome'], 'succeeded')

    def test_4xx_maps_failed(self):
        for behavior in ('error400', 'error401', 'error403', 'error404'):
            self.provider.behaviors['/provider/publish'] = behavior
            result = self.transport.dispatch(
                {
                    'action': 'external.publish',
                    'attempt_id': f'ATT-{behavior}',
                    'resource_id': 'external:publish',
                    'payload_digest': 'sha256:x',
                    'transport_key': self.transport.transport_key(f'ATT-{behavior}'),
                }
            )
            self.assertEqual(result['outcome'], 'failed', behavior)

    def test_429_maps_unknown(self):
        self.provider.behaviors['/provider/publish'] = 'error429'
        result = self.transport.dispatch(
            {
                'action': 'external.publish',
                'attempt_id': 'ATT-1',
                'resource_id': 'external:publish',
                'payload_digest': 'sha256:x',
                'transport_key': self._transport_key(),
            }
        )
        self.assertEqual(result['outcome'], 'unknown')

    def test_redirect_denied_no_followup_request(self):
        other = FakeProviderServer()
        self.provider.other_port = other.port
        self.provider.behaviors['/provider/publish'] = 'redirect'
        try:
            result = self.transport.dispatch(
                {
                    'action': 'external.publish',
                    'attempt_id': 'ATT-1',
                    'resource_id': 'external:publish',
                    'payload_digest': 'sha256:x',
                    'transport_key': self._transport_key(),
                }
            )
            self.assertEqual(result['outcome'], 'unknown')
            self.assertEqual(other.post_count, 0)
        finally:
            other.stop()

    def test_non_allowlisted_action_denied_pre_network(self):
        before = self.provider.post_count
        with self.assertRaises(ValueError) as caught:
            self.transport.dispatch(
                {
                    'action': 'unknown.action',
                    'attempt_id': 'ATT-1',
                    'resource_id': 'external:publish',
                    'payload_digest': 'sha256:x',
                    'transport_key': self._transport_key(),
                }
            )
        self.assertEqual(str(caught.exception), 'TRANSPORT_ENDPOINT_NOT_ALLOWED')
        self.assertEqual(self.provider.post_count, before)

    def test_off_origin_endpoint_denied_pre_network(self):
        transport = ExternalHttpTransport(
            endpoints={'external.publish': 'http://127.0.0.1:9/provider/publish'},
            allowed_origins={f'127.0.0.1:{self.provider.port}'},
            credential_resolver=lambda url: SECRET,
        )
        with self.assertRaises(ValueError) as caught:
            transport.dispatch(
                {
                    'action': 'external.publish',
                    'attempt_id': 'ATT-1',
                    'resource_id': 'external:publish',
                    'payload_digest': 'sha256:x',
                    'transport_key': transport.transport_key('ATT-1'),
                }
            )
        self.assertEqual(str(caught.exception), 'TRANSPORT_ENDPOINT_NOT_ALLOWED')
        self.assertEqual(self.provider.post_count, 0)

    def test_insecure_scheme_denied(self):
        transport = ExternalHttpTransport(
            endpoints={'external.publish': 'http://provider.example.com/publish'},
            allowed_origins={'provider.example.com'},
            credential_resolver=lambda url: SECRET,
        )
        with self.assertRaises(ValueError) as caught:
            transport.dispatch(
                {
                    'action': 'external.publish',
                    'attempt_id': 'ATT-1',
                    'resource_id': 'external:publish',
                    'payload_digest': 'sha256:x',
                    'transport_key': transport.transport_key('ATT-1'),
                }
            )
        self.assertEqual(str(caught.exception), 'TRANSPORT_INSECURE_SCHEME')
        self.assertEqual(self.provider.post_count, 0)

    def test_missing_credential_denied_pre_call(self):
        transport = ExternalHttpTransport(
            endpoints={'external.publish': self.provider.url('publish')},
            allowed_origins={f'127.0.0.1:{self.provider.port}'},
            credential_resolver=lambda url: None,
        )
        with self.assertRaises(ValueError) as caught:
            transport.dispatch(
                {
                    'action': 'external.publish',
                    'attempt_id': 'ATT-1',
                    'resource_id': 'external:publish',
                    'payload_digest': 'sha256:x',
                    'transport_key': transport.transport_key('ATT-1'),
                }
            )
        self.assertEqual(str(caught.exception), 'TRANSPORT_CREDENTIAL_UNAVAILABLE')
        self.assertEqual(self.provider.post_count, 0)

    def test_status_for_transport_recovers_after_restart_without_memory_history(self):
        self.provider.behaviors['/provider/publish'] = 'flaky'
        tkey = self._transport_key()
        first = self.transport.dispatch(
            {
                'action': 'external.publish',
                'attempt_id': 'ATT-1',
                'resource_id': 'external:publish',
                'payload_digest': 'sha256:x',
                'transport_key': tkey,
            }
        )
        self.assertEqual(first['outcome'], 'unknown')
        # Simulate process restart: a fresh transport instance with empty _history
        # must still be able to query the provider by transport_key.
        fresh = ExternalHttpTransport(
            endpoints={'external.publish': self.provider.url('publish')},
            allowed_origins={f'127.0.0.1:{self.provider.port}'},
            credential_resolver=lambda url: SECRET,
        )
        evidence = fresh.status_for_transport(tkey)
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence['outcome'], 'succeeded')

    def test_ambient_proxy_env_ignored(self):
        proxy = FakeProviderServer()
        try:
            proxy_url = f'http://127.0.0.1:{proxy.port}'
            with mock.patch.dict(os.environ, {'HTTP_PROXY': proxy_url, 'http_proxy': proxy_url}):
                result = self.transport.dispatch(
                    {
                        'action': 'external.publish',
                        'attempt_id': 'ATT-PROXY',
                        'resource_id': 'external:publish',
                        'payload_digest': 'sha256:x',
                        'transport_key': self.transport.transport_key('ATT-PROXY'),
                    }
                )
            self.assertEqual(result['outcome'], 'succeeded')
            self.assertEqual(proxy.post_count, 0)
            self.assertEqual(self.provider.post_count, 1)
        finally:
            proxy.stop()

    def test_status_query_sends_bearer_auth_and_handles_non_dict_and_oversized_body(self):
        self.provider.behaviors['/provider/publish'] = 'flaky'
        first = self.transport.dispatch(
            {
                'action': 'external.publish',
                'attempt_id': 'ATT-STAT',
                'resource_id': 'external:publish',
                'payload_digest': 'sha256:x',
                'transport_key': self.transport.transport_key('ATT-STAT'),
            }
        )
        self.assertEqual(first['outcome'], 'unknown')
        settled = self.transport.status(first['adapter_ref'])
        self.assertEqual(settled['outcome'], 'succeeded')
        self.assertEqual(self.provider.last_get_auth, 'Bearer ' + SECRET)
        self.provider.get_behaviors['/provider/publish'] = 'non_dict'
        self.assertEqual(self.transport.status(first['adapter_ref'])['outcome'], 'unknown')
        self.provider.get_behaviors['/provider/publish'] = 'oversized'
        self.assertEqual(self.transport.status(first['adapter_ref'])['outcome'], 'unknown')

    def test_userinfo_url_empty_credential_and_unsafe_request_id_handled(self):
        bad_url = 'https://user:pass@provider.example.com/publish'
        t_user = ExternalHttpTransport(
            endpoints={'external.publish': bad_url},
            allowed_origins={'user:pass@provider.example.com', 'provider.example.com'},
            credential_resolver=lambda url: SECRET,
        )
        with self.assertRaises(ValueError) as caught:
            t_user.dispatch(
                {
                    'action': 'external.publish',
                    'attempt_id': 'ATT-U1',
                    'resource_id': 'external:publish',
                    'payload_digest': 'sha256:x',
                    'transport_key': t_user.transport_key('ATT-U1'),
                }
            )
        self.assertEqual(str(caught.exception), 'TRANSPORT_ENDPOINT_NOT_ALLOWED')
        for bad_cred in ('', '   ', 'tok\r\nX-Injected: 1'):
            t_cred = ExternalHttpTransport(
                endpoints={'external.publish': self.provider.url('publish')},
                allowed_origins={f'127.0.0.1:{self.provider.port}'},
                credential_resolver=lambda url, c=bad_cred: c,
            )
            with self.assertRaises(ValueError) as caught_cred:
                t_cred.dispatch(
                    {
                        'action': 'external.publish',
                        'attempt_id': 'ATT-C1',
                        'resource_id': 'external:publish',
                        'payload_digest': 'sha256:x',
                        'transport_key': t_cred.transport_key('ATT-C1'),
                    }
                )
            self.assertEqual(str(caught_cred.exception), 'TRANSPORT_CREDENTIAL_UNAVAILABLE')
        self.provider.custom_request_id = 'bad id with spaces; DROP TABLE'
        result = self.transport.dispatch(
            {
                'action': 'external.publish',
                'attempt_id': 'ATT-RID',
                'resource_id': 'external:publish',
                'payload_digest': 'sha256:x',
                'transport_key': self.transport.transport_key('ATT-RID'),
            }
        )
        self.assertEqual(result['evidence_ref'], 'evidence:' + result['adapter_ref'])

    def test_allowed_resources_denies_mismatched_resource_pre_network(self):
        transport = ExternalHttpTransport(
            endpoints={'external.publish': self.provider.url('publish')},
            allowed_origins={f'127.0.0.1:{self.provider.port}'},
            credential_resolver=lambda url: SECRET,
            allowed_resources={'external.publish': {'external:publish'}},
        )
        with self.assertRaises(ValueError) as caught:
            transport.dispatch(
                {
                    'action': 'external.publish',
                    'attempt_id': 'ATT-1',
                    'resource_id': 'external:other',
                    'payload_digest': 'sha256:x',
                    'transport_key': transport.transport_key('ATT-1'),
                }
            )
        self.assertEqual(str(caught.exception), 'TRANSPORT_RESOURCE_NOT_ALLOWED')
        self.assertEqual(self.provider.post_count, 0)


class TransportPinningContractTests(unittest.TestCase):
    """T-PR3 Q3: resolve-and-validate pinning contract (resolver stub, no DNS)."""

    def setUp(self):
        self.provider = FakeProviderServer()
        self.calls: list[str] = []

    def tearDown(self):
        self.provider.stop()

    def _transport(self, resolved, endpoint='https://provider.example.com/publish'):
        def resolver(hostname):
            self.calls.append(hostname)
            return list(resolved)

        return ExternalHttpTransport(
            endpoints={'external.publish': endpoint},
            allowed_origins={'provider.example.com', f'127.0.0.1:{self.provider.port}'},
            credential_resolver=lambda url: SECRET,
            resolver=resolver,
        )

    def _attempt(self, transport, attempt_id='ATT-1'):
        return transport.dispatch(
            {
                'action': 'external.publish',
                'attempt_id': attempt_id,
                'resource_id': 'external:publish',
                'payload_digest': 'sha256:x',
                'transport_key': transport.transport_key(attempt_id),
            }
        )

    def test_loopback_exception_skips_resolution(self):
        transport = self._transport([], endpoint=self.provider.url('publish'))
        self.assertIsNone(transport._validated_address(self.provider.url('publish')))
        self.assertEqual(self.calls, [])

    def test_public_resolution_returns_pinned_ip(self):
        transport = self._transport(['93.184.216.34'])
        pinned = transport._validated_address('https://provider.example.com/publish')
        self.assertEqual(pinned, '93.184.216.34')
        self.assertEqual(self.calls, ['provider.example.com'])

    def test_private_resolution_denied_fail_closed(self):
        transport = self._transport(['10.0.0.5'])
        with self.assertRaises(ValueError) as caught:
            transport._validated_address('https://provider.example.com/publish')
        self.assertEqual(str(caught.exception), 'TRANSPORT_DNS_DENIED')

    def test_link_local_metadata_denied(self):
        transport = self._transport(['169.254.169.254'])
        with self.assertRaises(ValueError) as caught:
            transport._validated_address('https://provider.example.com/publish')
        self.assertEqual(str(caught.exception), 'TRANSPORT_DNS_DENIED')

    def test_cgnat_and_ipv4_mapped_cgnat_denied(self):
        for addr in ('100.64.0.1', '100.100.100.200', '::ffff:100.64.0.1'):
            transport = self._transport([addr])
            with self.assertRaises(ValueError, msg=addr) as caught:
                transport._validated_address('https://provider.example.com/publish')
            self.assertEqual(str(caught.exception), 'TRANSPORT_DNS_DENIED')

    def test_pinned_https_connection_wraps_socket_with_original_hostname(self):
        conn = _PinnedHTTPSConnection('provider.example.com', 443, pinned_ip='93.184.216.34')
        fake_sock = mock.MagicMock()
        wrapped_sock = mock.MagicMock()
        with (
            mock.patch('socket.create_connection', return_value=fake_sock) as create_conn,
            mock.patch.object(conn._context, 'wrap_socket', return_value=wrapped_sock) as wrap,
        ):
            conn.connect()
        create_conn.assert_called_once_with(('93.184.216.34', 443), conn.timeout)
        wrap.assert_called_once_with(fake_sock, server_hostname='provider.example.com')
        self.assertIs(conn.sock, wrapped_sock)

    def test_mixed_resolution_denied_fail_closed(self):
        transport = self._transport(['93.184.216.34', '10.0.0.5'])
        with self.assertRaises(ValueError) as caught:
            transport._validated_address('https://provider.example.com/publish')
        self.assertEqual(str(caught.exception), 'TRANSPORT_DNS_DENIED')

    def test_empty_resolution_denied_fail_closed(self):
        transport = self._transport([])
        with self.assertRaises(ValueError) as caught:
            transport._validated_address('https://provider.example.com/publish')
        self.assertEqual(str(caught.exception), 'TRANSPORT_DNS_DENIED')

    def test_dispatch_to_denied_resolution_never_connects(self):
        transport = self._transport(['192.168.1.10'])
        with self.assertRaises(ValueError) as caught:
            self._attempt(transport)
        self.assertEqual(str(caught.exception), 'TRANSPORT_DNS_DENIED')
        self.assertEqual(self.provider.post_count, 0)
        self.assertEqual(transport._history, [])

    def test_pinned_connection_mechanics_reach_server(self):
        # The pinned-connection classes are exercised directly against the
        # fake server; a real TLS-host pinning exercise happens at the
        # recorded live smoke (T-PR3c).
        pinned = _PinnedHTTPConnection('127.0.0.1', self.provider.port, pinned_ip='127.0.0.1')
        pinned.request(
            'POST',
            '/provider/publish',
            body=b'{}',
            headers={'Idempotency-Key': 'IDEM-PIN-1', 'Authorization': 'Bearer ' + SECRET},
        )
        response = pinned.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(self.provider.records.get('IDEM-PIN-1'), 'succeeded')


class TransportLedgerContractTests(unittest.TestCase):
    """Manager-level contract tests: the transport behind the real ledger."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Store(Path(self.tmp.name) / 'transport-ledger.db', fixture_bootstrap=True)
        d = self.s.db
        d.execute('INSERT INTO companies(id,state) VALUES (?,?)', ('C', 'active'))
        d.execute('INSERT INTO positions VALUES (?,?,?,?)', ('C', 'P', 'role.engineer@1', None))
        d.execute('INSERT INTO agents VALUES (?,?,?)', ('C', 'AGT', 'permanent'))
        d.execute('INSERT INTO appointments VALUES (?,?,?,?,?)', ('C', 'APT', 'AGT', 'P', 'active'))
        self.r = SQLitePolicyResolver(self.s)
        d.execute('INSERT INTO appointment_capabilities VALUES (?,?,?)', ('C', 'APT', 'cap.dispatch'))
        d.execute('INSERT INTO company_policy_versions VALUES (?,?,?)', ('C', 'pol@1', 1))
        rule = {
            'action': 'operation.dispatch',
            'eligible_roles': ['role.engineer@1'],
            'required_capabilities': ['cap.dispatch'],
            'allowed_task_states': [],
            'allowed_company_states': ['active'],
            'task_required': False,
            'approval_required': False,
            'risk_level': 'L2',
        }
        d.execute(
            'INSERT INTO company_policy_rules VALUES (?,?,?,?,?)',
            ('C', 'pol@1', 'operation.dispatch', json.dumps(rule), 3),
        )
        d.execute(
            'INSERT INTO policy_grants VALUES (?,?,?,?,?,?,?,?,?)',
            (
                'C',
                'G-EXT',
                'APT',
                None,
                'operation.dispatch',
                'external.publish@external:publish',
                (NOW + timedelta(hours=1)).isoformat(),
                5,
                1,
            ),
        )
        d.execute('INSERT INTO policy_budgets VALUES (?,?)', ('C', 10))
        self.provider = FakeProviderServer()
        self.transport = ExternalHttpTransport(
            endpoints={'external.publish': self.provider.url('publish')},
            allowed_origins={f'127.0.0.1:{self.provider.port}'},
            credential_resolver=lambda url: SECRET,
        )
        self.manager = ExternalOperationManager(self.s, self.transport)
        self.actor = Actor('C', 'AGT', 'APT')
        self.payload = {
            'attempt_id': 'ATT-1',
            'target_action': 'external.publish',
            'target_resource': 'external:publish',
            'target_payload': {'note': 'x'},
        }

    def tearDown(self):
        self.s.close()
        self.provider.stop()
        self.tmp.cleanup()

    def _run(self, payload, key='k1'):
        with self.s.tx():
            info = self.r.enforce(self.actor, 'operation.dispatch', payload)
            self.manager.authorize_dispatch(self.actor, payload, info, key)
        call = self.manager.execute_effect(self.actor, payload, info)
        with self.s.tx():
            return self.manager.settle_dispatch(self.actor, payload, call, key)

    def _audit_payloads(self):
        rows = self.s.db.execute('SELECT payload FROM audit_events').fetchall()
        return [r['payload'] for r in rows]

    def _db_values(self):
        values = []
        for row in self.s.db.execute('SELECT * FROM operation_attempts'):
            values.extend(str(v) for v in tuple(row))
        for row in self.s.db.execute('SELECT * FROM audit_events'):
            values.extend(str(v) for v in tuple(row))
        for row in self.s.db.execute('SELECT * FROM policy_gateway_receipts'):
            values.extend(str(v) for v in tuple(row))
        return values

    def test_secret_never_persisted_anywhere(self):
        self.provider.behaviors['/provider/publish'] = 'ok'
        result = self._run(self.payload)
        self.assertEqual(result['state'], 'succeeded')
        for value in self._db_values():
            self.assertNotIn(SECRET, value)
        for entry in self.transport._history:
            self.assertNotIn(SECRET, str(entry))
            self.assertIs(entry.get('credential_used'), True)

    def test_raw_response_body_never_persisted(self):
        self.provider.behaviors['/provider/publish'] = 'error400'
        result = self._run(self.payload)
        self.assertEqual(result['state'], 'failed')
        for value in self._db_values():
            self.assertNotIn(RAW_BODY_MARKER, value)

    def test_audit_coverage_across_outcomes(self):
        self.provider.behaviors['/provider/publish'] = 'ok'
        self._run(self.payload)
        self.provider.behaviors['/provider/publish'] = 'error500'
        payload2 = {
            'attempt_id': 'ATT-2',
            'target_action': 'external.publish',
            'target_resource': 'external:publish',
            'target_payload': {'n': 2},
        }
        self._run(payload2, key='k2')
        self.provider.behaviors['/provider/publish'] = 'error400'
        payload3 = {
            'attempt_id': 'ATT-3',
            'target_action': 'external.publish',
            'target_resource': 'external:publish',
            'target_payload': {'n': 3},
        }
        self._run(payload3, key='k3')
        events = {}
        for row in self.s.db.execute('SELECT event_type,count(*) AS n FROM audit_events GROUP BY event_type'):
            events[row['event_type']] = row['n']
        for event in ('operation.authorized', 'operation.dispatched'):
            self.assertEqual(events.get(event, 0), 3, event)
        for event in ('operation.succeeded', 'operation.unknown', 'operation.failed'):
            self.assertEqual(events.get(event, 0), 1, event)
        self.assertEqual(events.get('operation.cost_refunded', 0), 1)
        self.assertEqual(
            self.s.db.execute("SELECT state FROM operation_attempts WHERE id='ATT-2'").fetchone()['state'], 'unknown'
        )


if __name__ == '__main__':
    unittest.main()
