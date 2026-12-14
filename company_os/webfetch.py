"""Owner-approved read-only WebFetch provider slice (T-PR3 / #55).

The smallest provider-specific contract compatible with the operation
ledger: one fixed public URL, GET only, no credentials, bounded
response. It reuses ``ExternalHttpTransport``'s hardened pinned-opener
machinery (address validation, proxy/redirect denial) but deliberately
does NOT use its POST-of-attempt-metadata dispatch or its credential
resolver: a public fetch needs neither.

Evidence model (honest by construction):

- ``outcome`` is the *transport* outcome only: definitive HTTP results
  map to ``succeeded``/``failed``; timeouts, connection errors,
  redirects and 408/429/5xx map to ``unknown``.
- *Fetched content* is returned to the in-process caller by
  :meth:`WebFetchProvider.fetch` for operator inspection. The ledger
  path (:meth:`dispatch`) discards the body after hashing: only the
  SHA-256 digest, byte count and content type are retained. Raw bodies
  never enter SQLite, audit payloads or receipts.
- *Verification* means the complete body was read within bounds and
  hashed; ``fetched`` additionally requires an allowed content type.
- A public URL has no provider idempotency or status API, so no
  ``Idempotency-Key`` is sent and ``unknown`` stays ``unknown``:
  recovery can only report the locally recorded outcome, and the
  ledger's human-gated reconcile/decide path owns the rest. Nothing
  here blindly redispatches.

No real network request is made by the test suite: contract tests run
against an isolated loopback fake endpoint.
"""

from __future__ import annotations

import hashlib
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime

from .transport import DENY_4XX, ExternalHttpTransport

DEFAULT_ACTION = 'webfetch.fetch'
DEFAULT_MAX_BYTES = 65_536
DEFAULT_CONTENT_TYPES = frozenset({'text/html', 'text/plain', 'application/xhtml+xml', 'application/json'})


@dataclass(frozen=True)
class WebFetchConfig:
    """Fixed target configuration for one provider instance."""

    url: str
    action: str = DEFAULT_ACTION
    max_bytes: int = DEFAULT_MAX_BYTES
    timeout_seconds: float = 5.0
    allowed_content_types: frozenset[str] = DEFAULT_CONTENT_TYPES

    def __post_init__(self) -> None:
        parsed = urllib.parse.urlparse(self.url)
        if parsed.username is not None or parsed.password is not None:
            raise ValueError('WEBFETCH_URL_NOT_ALLOWED')
        if parsed.scheme != 'https' and parsed.hostname not in {'127.0.0.1', 'localhost', '::1'}:
            # http is only the documented loopback-harness exception,
            # mirroring ExternalHttpTransport._endpoint.
            raise ValueError('WEBFETCH_INSECURE_SCHEME')
        if not parsed.hostname:
            raise ValueError('WEBFETCH_URL_NOT_ALLOWED')
        if self.max_bytes < 1:
            raise ValueError('WEBFETCH_MAX_BYTES_INVALID')


@dataclass
class SmokeAuthorization:
    """Owner-controlled live-smoke window (#56): scope, expiry, bound, revocation.

    Constructing this object grants nothing by itself — it only becomes
    an authorization when the owner fills it in under the recorded GO
    procedure. Enforcement is pre-network: a revoked, expired,
    exhausted or off-target authorization raises before any request.
    """

    target_url: str
    expires_at: datetime
    max_fetches: int
    revoked: bool = False
    _used: int = 0

    def __post_init__(self) -> None:
        if self.expires_at.tzinfo is None or self.expires_at.utcoffset() is None:
            raise ValueError('WEBFETCH_SMOKE_EXPIRY_INVALID')
        if self.max_fetches < 1:
            raise ValueError('WEBFETCH_SMOKE_BOUND_INVALID')

    @property
    def remaining(self) -> int:
        return self.max_fetches - self._used

    def check(self, url: str) -> None:
        """Non-consuming validation (used by preflight)."""
        if self.revoked:
            raise ValueError('WEBFETCH_SMOKE_NOT_AUTHORIZED')
        if datetime.now(UTC) >= self.expires_at:
            raise ValueError('WEBFETCH_SMOKE_NOT_AUTHORIZED')
        if url != self.target_url:
            raise ValueError('WEBFETCH_SMOKE_NOT_AUTHORIZED')
        if self._used >= self.max_fetches:
            raise ValueError('WEBFETCH_SMOKE_NOT_AUTHORIZED')

    def consume(self, url: str) -> None:
        """Validate and spend one bounded fetch, before any network I/O."""
        self.check(url)
        self._used += 1

    def revoke(self) -> None:
        self.revoked = True


@dataclass(frozen=True)
class WebFetchResult:
    """One fetch's transport outcome, provenance and verification.

    ``content`` is in-memory only (bounded by ``max_bytes``); it is
    never persisted by this module or the ledger.
    """

    outcome: str
    status_code: int | None
    content_type: str | None
    byte_count: int
    content_sha256: str | None
    fetched: bool
    verified: bool
    evidence_ref: str | None
    content: bytes | None = None


class WebFetchProvider:
    """GET-only adapter implementing the ``ExternalAdapter`` protocol."""

    network_transport = True

    def __init__(self, config: WebFetchConfig, smoke_authorization: SmokeAuthorization | None = None):
        self.config = config
        self._smoke = smoke_authorization
        parsed = urllib.parse.urlparse(config.url)
        # Composition: reuse the hardened transport's endpoint/origin
        # checks, address pinning and redirect/proxy denial. The
        # credential resolver is never invoked on the fetch path.
        self._transport = ExternalHttpTransport(
            endpoints={config.action: config.url},
            allowed_origins={parsed.netloc},
            credential_resolver=lambda _url: None,
            timeout_seconds=config.timeout_seconds,
        )
        self._transport._endpoint(config.action)
        self._history: list[dict] = []

    def preflight(self, action: str) -> None:
        """Pre-Phase-1 validation with NO credential requirement."""
        if action != self.config.action:
            raise ValueError('WEBFETCH_ACTION_NOT_ALLOWED')
        url = self._transport._endpoint(action)
        if self._smoke is not None:
            self._smoke.check(url)
        self._transport._validated_address(url)

    @staticmethod
    def transport_key(attempt_id: str) -> str:
        """Ledger-local identity (G-T4 shape); NOT sent to the provider."""
        return 'IDEM-' + attempt_id

    def _allowed_content_type(self, raw: str | None) -> str | None:
        if not raw:
            return None
        media_type = raw.split(';', 1)[0].strip().lower()
        return media_type if media_type in self.config.allowed_content_types else None

    def _read_bounded(self, resp: object, deadline: float) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError('WEBFETCH_READ_DEADLINE_EXCEEDED')
            chunk = resp.read(min(8192, self.config.max_bytes + 1 - total))  # type: ignore[attr-defined]
            if not chunk:
                break
            total += len(chunk)
            if total > self.config.max_bytes:
                raise ValueError('WEBFETCH_BODY_TOO_LARGE')
            chunks.append(chunk)
        return b''.join(chunks)

    def fetch(self) -> WebFetchResult:
        """Perform the single GET and return outcome + bounded content."""
        url = self._transport._endpoint(self.config.action)
        if self._smoke is not None:
            # Pre-network enforcement: raises before any request is built.
            self._smoke.consume(url)
        # Fixed allowlisted URL (validated in config + _endpoint); GET only.
        request = urllib.request.Request(  # noqa: S310
            url,
            method='GET',
            headers={'Accept': ', '.join(sorted(self.config.allowed_content_types))},
        )
        deadline = time.monotonic() + self.config.timeout_seconds
        try:
            with self._transport._open_pinned(url, request) as resp:
                status_code = resp.status
                content_type = self._allowed_content_type(resp.headers.get('Content-Type'))
                body = self._read_bounded(resp, deadline)
        except urllib.error.HTTPError as exc:
            # Definitive 4xx are failures; redirects (denied) and
            # 408/429/5xx stay unknown — exactly the generic transport's
            # mapping, including its unsupported-status evidence rule.
            outcome = 'failed' if exc.code in DENY_4XX else 'unknown'
            return WebFetchResult(outcome, exc.code, None, 0, None, False, False, None)
        except ValueError:
            # Body exceeded the configured bound: a definitive result,
            # not usable research content.
            return WebFetchResult('failed', None, None, 0, None, False, False, None)
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError):
            return WebFetchResult('unknown', None, None, 0, None, False, False, None)
        digest = 'sha256:' + hashlib.sha256(body).hexdigest()
        fetched = content_type is not None
        return WebFetchResult(
            outcome='succeeded' if fetched else 'failed',
            status_code=status_code,
            content_type=content_type,
            byte_count=len(body),
            content_sha256=digest,
            fetched=fetched,
            verified=True,
            evidence_ref='webfetch:' + digest,
            content=body,
        )

    def dispatch(self, attempt: dict) -> dict:
        """Ledger dispatch: fetch, retain only digest provenance, drop body."""
        if attempt.get('action') != self.config.action:
            raise ValueError('WEBFETCH_ACTION_NOT_ALLOWED')
        result = self.fetch()
        adapter_ref = f'WEBFETCH-{len(self._history) + 1:04d}'
        self._history.append(
            {
                'adapter_ref': adapter_ref,
                'transport_key': attempt.get('transport_key'),
                'outcome': result.outcome,
                'evidence_ref': result.evidence_ref,
                'content_sha256': result.content_sha256,
                'content_type': result.content_type,
                'byte_count': result.byte_count,
            }
        )
        return {
            'outcome': result.outcome,
            'adapter_ref': adapter_ref,
            'evidence_ref': result.evidence_ref or adapter_ref,
        }

    def status(self, adapter_ref: str) -> dict | None:
        """Local completion record only — the provider has no status API."""
        for item in self._history:
            if item['adapter_ref'] == adapter_ref:
                return {'outcome': item['outcome'], 'adapter_ref': adapter_ref}
        return None

    def status_for_transport(self, transport_key: str) -> dict | None:
        """Recovery evidence is the local fetch record, nothing more.

        An ``unknown`` record stays ``unknown`` forever (no provider
        evidence can settle it); the ledger then requires human
        reconciliation instead of blind redispatch.
        """
        for item in self._history:
            if item.get('transport_key') == transport_key:
                return {'outcome': item['outcome'], 'adapter_ref': item['adapter_ref']}
        return None
