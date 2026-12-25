"""Built-in session cookie authentication and rate limiting for public Hub deployments (Opsi 3)."""

from __future__ import annotations

import hashlib
import hmac
import http.cookies
import threading
import time
from collections import deque


COOKIE_NAME = "openbill_session"
SESSION_TTL_SEC = 30 * 86400  # 30 days
MAX_FAILED_ATTEMPTS = 8
RATE_WINDOW_SEC = 300  # 5 minutes


class SessionAuth:
    """Stateless HMAC-SHA256 signed session cookie auth with per-IP brute-force protection."""

    def __init__(self, password: str) -> None:
        self._password = (password or "").strip()
        self._key = (
            hmac.new(self._password.encode("utf-8"), b"openbill-session-v1", hashlib.sha256).digest()
            if self._password
            else b""
        )
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self._password)

    def _sign(self, exp_ts: int) -> str:
        msg = f"v1:{exp_ts}".encode("ascii")
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()

    def create_token(self, now: float | None = None) -> str:
        exp_ts = int((now if now is not None else time.time()) + SESSION_TTL_SEC)
        return f"{exp_ts}.{self._sign(exp_ts)}"

    def verify_token(self, token: str | None, now: float | None = None) -> bool:
        if not self.enabled:
            return True
        if not token or "." not in token:
            return False
        exp_str, sig = token.split(".", 1)
        if not exp_str.isdigit():
            return False
        exp_ts = int(exp_str)
        cur = now if now is not None else time.time()
        if exp_ts <= cur:
            return False
        expected = self._sign(exp_ts)
        return hmac.compare_digest(sig, expected)

    def verify_cookie_header(self, cookie_header: str | None) -> bool:
        if not self.enabled:
            return True
        if not cookie_header:
            return False
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(cookie_header)
        except http.cookies.CookieError:
            return False
        morsel = jar.get(COOKIE_NAME)
        if morsel is None:
            return False
        return self.verify_token(morsel.value)

    def is_rate_limited(self, client_ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._failures.get(client_ip)
            if not q:
                return False
            while q and (now - q[0]) > RATE_WINDOW_SEC:
                q.popleft()
            return len(q) >= MAX_FAILED_ATTEMPTS

    def attempt_login(self, password: str, client_ip: str) -> tuple[bool, bool, str | None]:
        """Return (ok, rate_limited, session_token)."""
        if not self.enabled:
            return True, False, None
        if self.is_rate_limited(client_ip):
            return False, True, None
        if hmac.compare_digest((password or "").strip(), self._password):
            with self._lock:
                self._failures.pop(client_ip, None)
            return True, False, self.create_token()
        now = time.monotonic()
        with self._lock:
            q = self._failures.setdefault(client_ip, deque())
            q.append(now)
            while q and (now - q[0]) > RATE_WINDOW_SEC:
                q.popleft()
        return False, False, None

    def build_set_cookie(self, token: str, *, secure: bool) -> str:
        parts = [
            f"{COOKIE_NAME}={token}",
            "Path=/",
            f"Max-Age={SESSION_TTL_SEC}",
            "HttpOnly",
            "SameSite=Lax",
        ]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)

    def build_clear_cookie(self, *, secure: bool) -> str:
        parts = [
            f"{COOKIE_NAME}=",
            "Path=/",
            "Max-Age=0",
            "HttpOnly",
            "SameSite=Lax",
        ]
        if secure:
            parts.append("Secure")
        return "; ".join(parts)
