"""Dashboard login: argon2 hashes, rate limiting, server-side sessions, re-authentication."""
from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass, field

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

REAUTH_SECONDS = 300
MAX_FAILURES, WINDOW_S, LOCK_S = 5, 300, 900
_hasher = PasswordHasher()
_DUMMY = _hasher.hash("neeldesk-dummy-password")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash or _DUMMY, password) and bool(password_hash)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


@dataclass
class Session:
    user: str
    created: float
    last_seen: float
    reauth_at: float = 0.0
    csrf: str = field(default_factory=lambda: secrets.token_urlsafe(24))


class Auth:
    def __init__(self, user: str, password_hash: str, hours: int = 12, clock=time.monotonic):
        self.user, self.password_hash, self.ttl, self.clock = user, password_hash, hours * 3600, clock
        self.sessions: dict[str, Session] = {}
        self.failures: dict[str, list[float]] = {}
        self.locked: dict[str, float] = {}

    @property
    def configured(self) -> bool:
        return bool(self.password_hash)

    def locked_for(self, ip: str) -> int:
        until = self.locked.get(ip, 0)
        return max(0, int(until - self.clock()))

    def _fail(self, ip: str) -> None:
        now = self.clock()
        recent = [t for t in self.failures.get(ip, []) if now - t < WINDOW_S] + [now]
        self.failures[ip] = recent
        if len(recent) >= MAX_FAILURES:
            self.locked[ip] = now + LOCK_S
            self.failures[ip] = []

    def login(self, ip: str, user: str, password: str) -> str | None:
        """Returns a session token, or None. The same work is done for a wrong user."""
        if self.locked_for(ip):
            return None
        user_ok = hmac.compare_digest(user.encode(), self.user.encode())
        pass_ok = verify_password(self.password_hash if user_ok else "", password)
        if not (user_ok and pass_ok and self.configured):
            self._fail(ip)
            return None
        self.failures.pop(ip, None)
        token = secrets.token_urlsafe(32)
        now = self.clock()
        self.sessions[token] = Session(user, now, now, reauth_at=now)  # logging in counts as fresh
        return token

    def get(self, token: str | None) -> Session | None:
        s = self.sessions.get(token or "")
        if not s:
            return None
        now = self.clock()
        if now - s.created > self.ttl:
            del self.sessions[token]
            return None
        s.last_seen = now
        return s

    def reauth(self, ip: str, token: str, password: str) -> bool:
        s = self.get(token)
        if not s or self.locked_for(ip):
            return False
        if not verify_password(self.password_hash, password):
            self._fail(ip)
            return False
        s.reauth_at = self.clock()
        return True

    def fresh(self, s: Session) -> bool:
        return self.clock() - s.reauth_at < REAUTH_SECONDS

    def logout(self, token: str | None) -> None:
        self.sessions.pop(token or "", None)
