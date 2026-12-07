"""Password check, sessions and brute-force protection for the browser view (no third-party dependencies)."""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from typing import Dict, Optional, Tuple

PBKDF2_ROUNDS = 150_000                # ~60 ms per attempt: negligible for a user, expensive for a guesser
MIN_PASSWORD_LEN = 8


class Locked(Exception):
    """Too many wrong passwords from this address."""

    def __init__(self, seconds: float) -> None:
        super().__init__(f"locked for {seconds:.0f} s")
        self.seconds = seconds


def password_problem(password: str) -> Optional[str]:
    if len(password) < MIN_PASSWORD_LEN:
        return f"the web password must be at least {MIN_PASSWORD_LEN} characters long"
    return None


class Auth:
    """One shared password. A correct login returns a random session token (stored server-side, sent as an HttpOnly cookie).
    After ``max_failures`` wrong passwords an address is locked out for 30 s, doubling with every further failure (max 1 h)."""

    def __init__(self, password: str, session_ttl_s: float = 12 * 3600.0, max_failures: int = 5, lock_base_s: float = 30.0,
                 clock=time.monotonic) -> None:
        self._salt = os.urandom(16)
        self._digest = self._hash(password)
        self.ttl, self.max_failures, self.lock_base = float(session_ttl_s), int(max_failures), float(lock_base_s)
        self._clock = clock
        self._sessions: Dict[str, float] = {}
        self._fail: Dict[str, Tuple[int, float]] = {}            # address -> (consecutive failures, locked until)
        self._lock = threading.Lock()

    def _hash(self, password: str) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), self._salt, PBKDF2_ROUNDS)

    def locked_for(self, ip: str) -> float:
        with self._lock:
            _n, until = self._fail.get(ip, (0, 0.0))
            return max(0.0, until - self._clock())

    def login(self, ip: str, given: str) -> Optional[str]:
        """The session token for a correct password, None for a wrong one; raises ``Locked`` while locked out."""
        remaining = self.locked_for(ip)
        if remaining > 0:
            raise Locked(remaining)
        ok = hmac.compare_digest(self._hash(given or ""), self._digest)          # constant time
        with self._lock:
            if ok:
                self._fail.pop(ip, None)
                self._purge()
                token = secrets.token_urlsafe(32)
                self._sessions[token] = self._clock() + self.ttl
                return token
            n, _until = self._fail.get(ip, (0, 0.0))
            n += 1
            until = 0.0
            if n >= self.max_failures:
                until = self._clock() + min(3600.0, self.lock_base * 2 ** (n - self.max_failures))
            self._fail[ip] = (n, until)
        return None

    def valid(self, token: Optional[str]) -> bool:
        if not token:
            return False
        with self._lock:
            exp = self._sessions.get(token)
            if exp is None:
                return False
            now = self._clock()
            if exp < now:
                del self._sessions[token]
                return False
            self._sessions[token] = now + self.ttl                # sliding expiry
            return True

    def logout(self, token: Optional[str]) -> None:
        with self._lock:
            self._sessions.pop(token or "", None)

    def sessions(self) -> int:
        with self._lock:
            self._purge()
            return len(self._sessions)

    def _purge(self) -> None:
        now = self._clock()
        for t in [t for t, e in self._sessions.items() if e < now]:
            del self._sessions[t]
