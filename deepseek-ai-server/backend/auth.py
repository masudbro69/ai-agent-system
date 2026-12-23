"""API keys, roles, rate limiting and the optional gateway secret."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass

from fastapi import Depends, Request

from .errors import APIError

GATEWAY_HEADER = "x-gateway-secret"


@dataclass(frozen=True)
class Principal:
    id: str
    name: str
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def hash_key(key: str) -> str:
    # Keys carry 256 bits of randomness, so a fast hash is enough; there is nothing to brute-force.
    return hashlib.sha256(key.encode()).hexdigest()


def generate_key() -> tuple[str, str, str]:
    """Return (plaintext, hash, hint). The plaintext is shown once and never stored."""
    key = "sk-ds-" + secrets.token_urlsafe(32)
    return key, hash_key(key), f"{key[:9]}…{key[-4:]}"


class RateLimiter:
    """Sliding one-minute window, in memory. Correct because the server runs as one process."""

    WINDOW = 60.0

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, bucket: str, limit: int) -> int | None:
        """Record a hit. Returns None if allowed, otherwise the seconds to wait."""
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > 5_000:
                self._hits = {k: d for k, d in self._hits.items() if d and now - d[-1] < self.WINDOW}
            hits = self._hits.setdefault(bucket, deque())
            while hits and now - hits[0] >= self.WINDOW:
                hits.popleft()
            if len(hits) >= limit:
                return max(1, int(self.WINDOW - (now - hits[0])) + 1)
            hits.append(now)
            return None


def _limited(wait: int, what: str) -> APIError:
    return APIError(
        429, f"Too many {what}. Try again in {wait} seconds.",
        code="rate_limit_exceeded", type_="rate_limit_error", retry_after=wait,
    )


def via_gateway(request: Request) -> bool:
    """True if the request proved it came through our gateway."""
    secret = request.app.state.settings.gateway_secret
    return secret is not None and hmac.compare_digest(
        request.headers.get(GATEWAY_HEADER, "").encode(), secret.get_secret_value().encode()
    )


def client_ip(request: Request) -> str:
    # Anyone can send this header, so believe it only when our own gateway set it.
    if via_gateway(request) and (ip := request.headers.get("x-client-ip")):
        return ip
    return request.client.host if request.client else "unknown"


def authenticate(request: Request) -> Principal:
    state = request.app.state
    if state.settings.gateway_secret is not None and not via_gateway(request):
        raise APIError(403, "Direct access is disabled. Use the public gateway URL.",
                       code="gateway_required", type_="permission_error")

    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    if scheme.lower() == "bearer" and token:
        admin_key = state.settings.admin_api_key.get_secret_value()
        if hmac.compare_digest(token.encode(), admin_key.encode()):
            return Principal("admin", "Server admin", "admin")
        if row := state.db.find_key(hash_key(token)):
            state.db.touch_key(row["id"])
            return Principal(row["id"], row["name"], row["role"])

    # Only failures are counted, so a guesser can never lock out someone with a valid key.
    if wait := state.limiter.check(f"auth-fail:{client_ip(request)}", 20):
        raise _limited(wait, "failed sign-in attempts")
    raise APIError(401, "Missing or invalid API key. Send it as: Authorization: Bearer <key>",
                   code="invalid_api_key", type_="authentication_error")


def require_user(request: Request, who: Principal = Depends(authenticate)) -> Principal:
    if wait := request.app.state.limiter.check(f"api:{who.id}", 300):
        raise _limited(wait, "requests")
    return who


def require_admin(who: Principal = Depends(require_user)) -> Principal:
    if not who.is_admin:
        raise APIError(403, "This endpoint needs an admin key.",
                       code="admin_required", type_="permission_error")
    return who


def limit_completions(request: Request, who: Principal = Depends(require_user)) -> Principal:
    limit = request.app.state.runtime.rate_limit_rpm
    if wait := request.app.state.limiter.check(f"chat:{who.id}", limit):
        raise _limited(wait, "completions")
    return who
