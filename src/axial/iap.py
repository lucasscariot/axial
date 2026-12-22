"""Identity-Aware Proxy: verify the signed `X-Goog-IAP-JWT-Assertion` header.

IAP signs every request it lets through with an ES256 JWT whose audience names the protected
resource. The plain `X-Goog-Authenticated-User-Email` header carries no proof: anything that
reaches the service without passing through IAP can set it. With server.trust_iap_user on,
Axial takes the viewer's email from a verified assertion only.
See https://cloud.google.com/iap/docs/signed-headers-howto.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from typing import Any

IAP_JWT_HEADER = "x-goog-iap-jwt-assertion"
IAP_ISSUER = "https://cloud.google.com/iap"
IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key"  # {kid: PEM public key}
IAP_ALGORITHM = "ES256"
CLOCK_SKEW_SECONDS = 30  # what Google's guide allows for exp and iat
MAX_ASSERTION = 8192
# App Engine, a load balancer backend service, or IAP enabled on a Cloud Run service directly
AUDIENCE = re.compile(r"^/projects/\d+/(apps/[^/\s]+|global/backendServices/\d+|locations/[^/\s]+/services/[^/\s]+)$")
CERTS_TTL_SECONDS = 3600.0
CERTS_MIN_REFRESH_SECONDS = 60.0  # an unknown key id refetches the keys at most this often
EMAIL = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
MAX_EMAIL = 254


class IapError(Exception):
    """A request whose IAP assertion is missing or does not verify."""


def iap_email(value: str | None) -> str | None:
    """The lowercased email in an IAP identity value, or None for anything else.

    IAP prefixes the email with its identity namespace (`accounts.google.com:jane@example.com`).
    """
    if not isinstance(value, str) or not value or len(value) > 2 * MAX_EMAIL:
        return None
    email = value.rpartition(":")[2].strip().lower()  # drop the accounts.google.com: namespace
    return email if len(email) <= MAX_EMAIL and EMAIL.match(email) else None


class _CachedCerts:
    """A google-auth transport that serves the IAP key file from memory between refreshes.

    IAP rotates its keys rarely, so fetching them on every request would only add latency and
    a dependency on gstatic.com being reachable.
    """

    def __init__(self, fetch: Callable[..., Any] | None = None, ttl: float = CERTS_TTL_SECONDS):
        if fetch is None:
            import google.auth.transport.requests

            fetch = google.auth.transport.requests.Request()
        self._fetch = fetch
        self._ttl = ttl
        self._lock = threading.Lock()
        self._cached: dict[str, tuple[float, Any]] = {}

    def __call__(self, url: str, method: str = "GET", **kwargs):
        with self._lock:
            hit = self._cached.get(url)
            if hit and time.monotonic() - hit[0] < self._ttl:
                return hit[1]
            response = self._fetch(url, method=method, **kwargs)
            if response.status == 200:
                self._cached[url] = (time.monotonic(), response)
            return response

    def expire(self, url: str, min_age: float) -> bool:
        """Forget the cached response for url if it is at least min_age seconds old."""
        with self._lock:
            hit = self._cached.get(url)
            if hit and time.monotonic() - hit[0] >= min_age:
                del self._cached[url]
                return True
            return False


class IapVerifier:
    """Checks IAP's signed header and returns the viewer's email."""

    def __init__(self, audience: str, *, certs_url: str = IAP_CERTS_URL, fetch: Callable[..., Any] | None = None):
        if not AUDIENCE.match(audience or ""):
            raise ValueError(f"not an IAP audience: {audience!r}")
        self.audience = audience
        self.certs_url = certs_url
        self._request = _CachedCerts(fetch)

    def _decode(self, assertion: str) -> dict:
        from google.oauth2 import id_token

        return dict(id_token.verify_token(assertion, self._request, audience=self.audience,
                                          certs_url=self.certs_url, clock_skew_in_seconds=CLOCK_SKEW_SECONDS))

    def verify(self, assertion: str | None) -> str:
        """The verified viewer email in assertion; raises IapError for anything else."""
        from google.auth import exceptions, jwt

        if not assertion:
            raise IapError("missing IAP assertion")
        if len(assertion) > MAX_ASSERTION:
            raise IapError("IAP assertion too long")
        try:
            header = jwt.decode_header(assertion)
        except (ValueError, TypeError):
            raise IapError("malformed IAP assertion") from None
        if not isinstance(header, dict) or header.get("alg") != IAP_ALGORITHM:
            raise IapError("IAP assertion is not signed with ES256")
        try:
            try:
                claims = self._decode(assertion)
            except ValueError as e:
                # a key id we have not seen: IAP may have rotated its keys since the last fetch
                if "not found" not in str(e) or not self._request.expire(self.certs_url, CERTS_MIN_REFRESH_SECONDS):
                    raise
                claims = self._decode(assertion)
        except (ValueError, TypeError, exceptions.GoogleAuthError) as e:
            raise IapError(f"IAP assertion did not verify: {e}") from None
        if claims.get("iss") != IAP_ISSUER:
            raise IapError("IAP assertion has the wrong issuer")
        email = iap_email(claims.get("email"))
        if email is None:
            raise IapError("IAP assertion has no usable email")
        return email
