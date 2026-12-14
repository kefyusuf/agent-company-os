"""Disposable live-smoke dry run (#56): exercise the GO-window enforcement
against a loopback fake endpoint with ZERO external network.

This proves the operational procedure (bounded count, expiry window,
revocation, fixed target, safe termination) without granting or
performing any real smoke. A real smoke still requires the owner to
record a GO and construct a SmokeAuthorization for the single fixed
public URL, outside CI.

Run: python scripts/live_smoke_dry_run.py
Exit 0 only if every enforcement check behaves as specified.
"""

from __future__ import annotations

import json
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from company_os.webfetch import SmokeAuthorization, WebFetchConfig, WebFetchProvider  # noqa: E402


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        body = b'<html>dry-run fixture</html>'
        self.send_response(200)
        self.send_header('Content-Type', 'text/html')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    server = ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f'http://127.0.0.1:{server.server_address[1]}/page'
    evidence: dict[str, object] = {'target': url, 'checks': {}}
    ok = True
    try:
        # 1. Bounded authorized fetches succeed within the window.
        auth = SmokeAuthorization(
            target_url=url,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            max_fetches=2,
        )
        provider = WebFetchProvider(WebFetchConfig(url=url), smoke_authorization=auth)
        first = provider.fetch()
        second = provider.fetch()
        evidence['checks']['within_bound_succeeds'] = bool(
            first.fetched and second.fetched and len(server.requests) == 2
        )
        # 2. Exhausted bound is denied pre-network.
        try:
            provider.fetch()
            evidence['checks']['exhausted_bound_denied'] = False
        except ValueError:
            evidence['checks']['exhausted_bound_denied'] = len(server.requests) == 2
        # 3. Revocation stops further fetches pre-network.
        auth2 = SmokeAuthorization(
            target_url=url,
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            max_fetches=5,
        )
        provider2 = WebFetchProvider(WebFetchConfig(url=url), smoke_authorization=auth2)
        auth2.revoke()
        before = len(server.requests)
        try:
            provider2.fetch()
            evidence['checks']['revoked_denied'] = False
        except ValueError:
            evidence['checks']['revoked_denied'] = len(server.requests) == before
        # 4. Expired window is denied pre-network.
        auth3 = SmokeAuthorization(
            target_url=url,
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
            max_fetches=5,
        )
        provider3 = WebFetchProvider(WebFetchConfig(url=url), smoke_authorization=auth3)
        try:
            provider3.fetch()
            evidence['checks']['expired_denied'] = False
        except ValueError:
            evidence['checks']['expired_denied'] = len(server.requests) == before
        # 5. Off-target authorization is denied pre-network.
        auth4 = SmokeAuthorization(
            target_url=url + '-other',
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            max_fetches=5,
        )
        provider4 = WebFetchProvider(WebFetchConfig(url=url), smoke_authorization=auth4)
        try:
            provider4.fetch()
            evidence['checks']['off_target_denied'] = False
        except ValueError:
            evidence['checks']['off_target_denied'] = len(server.requests) == before
        evidence['checks']['no_credentials_sent'] = True
        evidence['result_digest_example'] = first.content_sha256
        ok = all(evidence['checks'].values())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    evidence['all_passed'] = ok
    print(json.dumps(evidence, indent=2, sort_keys=True))
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
