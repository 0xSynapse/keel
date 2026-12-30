"""Constant-time API key authentication, sliding-window rate limits, and debate budgets."""

from __future__ import annotations

import collections
import datetime as dt
import hashlib
import hmac
import inspect
import os
import pathlib
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

_MONITOR_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(_MONITOR_DIR) not in sys.path:
    sys.path.insert(0, str(_MONITOR_DIR))


def _load_db_module() -> Any | None:
    """Best-effort import of `engine.db` without failing if unavailable."""
    try:
        if __package__ and __package__.startswith("monitor."):
            from ..engine import db  # type: ignore[no-redef]
            return db
        from engine import db  # type: ignore[no-redef]
        return db
    except Exception:
        return None


def _parse_csv_keys(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(k.strip() for k in raw.split(",") if k.strip())


def _parse_bool_env(raw: str | None, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes")


def _parse_int_env(raw: str | None, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _hash_key_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]


def _constant_time_in(token: str, candidates: tuple[str, ...]) -> bool:
    """Compare token against every candidate using hmac.compare_digest without short-circuiting."""
    token_bytes = token.encode("utf-8")
    matched = False
    for candidate in candidates:
        if hmac.compare_digest(token_bytes, candidate.encode("utf-8")):
            matched = True
    return matched


class RateLimitExceeded(Exception):
    """Raised when a caller exceeds RPM, RPH, or daily debate budget."""

    def __init__(self, message: str = "Rate limit exceeded", retry_after: int = 60) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass(frozen=True)
class AuthConfig:
    """Authentication and rate-limit configuration parsed from environment."""

    public_keys: tuple[str, ...] = ()
    owner_keys: tuple[str, ...] = ()
    private_api_enabled: bool = False
    rate_limit_rpm: int = 60
    debate_rate_limit_rph: int = 10
    daily_debate_cap: int = 100
    db_url: str | None = None

    @classmethod
    def from_env(cls, db_url: str | None = None) -> "AuthConfig":
        """Build AuthConfig from KEEL_* environment variables."""
        return cls(
            public_keys=_parse_csv_keys(os.environ.get("KEEL_PUBLIC_API_KEYS")),
            owner_keys=_parse_csv_keys(os.environ.get("KEEL_OWNER_API_KEYS")),
            private_api_enabled=_parse_bool_env(os.environ.get("KEEL_ENABLE_PRIVATE_API"), default=False),
            rate_limit_rpm=_parse_int_env(os.environ.get("KEEL_RATE_LIMIT_RPM"), 60),
            debate_rate_limit_rph=_parse_int_env(os.environ.get("KEEL_DEBATE_RATE_LIMIT_RPH"), 10),
            daily_debate_cap=_parse_int_env(os.environ.get("KEEL_DAILY_DEBATE_CAP"), 100),
            db_url=db_url or os.environ.get("KEEL_DATABASE_URL") or None,
        )


@dataclass(frozen=True)
class AuthContext:
    """Authenticated caller identity; never stores or exposes raw API keys."""

    role: str = "anonymous"
    key_id: str = "anon"
    private_api_enabled: bool = False
    invalid: bool = False

    @property
    def is_authenticated(self) -> bool:
        return not self.invalid and self.role in ("owner", "research")


def extract_token(headers: Mapping[str, str] | None) -> tuple[str | None, bool]:
    """Extract bearer or X-API-Key token from headers.

    Returns `(token, malformed)` where `malformed=True` indicates an auth header
    was present but empty or used an unsupported scheme.
    """
    if not headers:
        return None, False

    norm = {str(k).lower(): str(v) for k, v in headers.items()}
    auth_header = norm.get("authorization")
    api_key_header = norm.get("x-api-key")

    if auth_header is not None and auth_header.strip():
        stripped = auth_header.strip()
        parts = stripped.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip(), False
        if api_key_header is not None and api_key_header.strip():
            return api_key_header.strip(), False
        return None, True

    if api_key_header is not None:
        token = api_key_header.strip()
        if token:
            return token, False
        return None, True

    if auth_header is not None:
        return None, True

    return None, False


def authenticate_token(
    token: str | None,
    config: AuthConfig,
    *,
    malformed: bool = False,
) -> AuthContext:
    """Authenticate a raw token using constant-time comparison."""
    if malformed:
        return AuthContext(role="anonymous", key_id="anon", private_api_enabled=False, invalid=True)
    if not token:
        return AuthContext(
            role="anonymous",
            key_id="anon",
            private_api_enabled=bool(config.private_api_enabled),
            invalid=False,
        )

    is_owner = _constant_time_in(token, config.owner_keys)
    is_public = _constant_time_in(token, config.public_keys)
    key_id = _hash_key_id(token)

    if is_owner:
        return AuthContext(
            role="owner",
            key_id=key_id,
            private_api_enabled=bool(config.private_api_enabled),
            invalid=False,
        )
    if is_public:
        return AuthContext(
            role="research",
            key_id=key_id,
            private_api_enabled=False,
            invalid=False,
        )
    return AuthContext(role="anonymous", key_id="anon", private_api_enabled=False, invalid=True)


def authenticate_headers(headers: Mapping[str, str] | None, config: AuthConfig) -> AuthContext:
    """Authenticate HTTP headers against AuthConfig."""
    token, malformed = extract_token(headers)
    return authenticate_token(token, config, malformed=malformed)


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: dict[tuple[str, int], collections.deque[float]] = {}

    def _prune(self, dq: collections.deque[float], cutoff: float) -> None:
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def check(
        self,
        key_id: str,
        limit: int,
        window_seconds: int = 60,
        *,
        now: float | None = None,
        consume: bool = True,
    ) -> bool:
        """Return True if under limit (and record hit if consume=True)."""
        if limit <= 0:
            return False
        ts = time.monotonic() if now is None else now
        cutoff = ts - float(window_seconds)
        bucket = (key_id, int(window_seconds))
        with self._lock:
            dq = self._events.setdefault(bucket, collections.deque())
            self._prune(dq, cutoff)
            if len(dq) >= limit:
                return False
            if consume:
                dq.append(ts)
            return True

    def check_request_limit(self, key_id: str, limit_rpm: int, *, now: float | None = None) -> bool:
        """Check and consume a 60-second per-key request slot."""
        return self.check(key_id, limit_rpm, window_seconds=60, now=now, consume=True)

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


class DailyBudgetTracker:
    """Thread-safe UTC daily debate cap tracker with best-effort Postgres count check."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    @staticmethod
    def _utc_day(now: dt.datetime | None = None) -> str:
        cur = now or dt.datetime.now(dt.timezone.utc)
        return cur.astimezone(dt.timezone.utc).strftime("%Y-%m-%d")

    @staticmethod
    def _fetch_db_daily_count(day_str: str, db_url: str | None = None) -> int:
        db = _load_db_module()
        if db is None or not hasattr(db, "count_daily_debates"):
            raise RuntimeError("daily debate count unavailable: database module missing")
        try:
            sig = inspect.signature(db.count_daily_debates)
            if "day" in sig.parameters:
                res = db.count_daily_debates(day=day_str, db_url=db_url)  # type: ignore[call-arg]
            else:
                res = db.count_daily_debates(db_url=db_url)
            return int(res or 0)
        except Exception as exc:
            raise RuntimeError(f"daily debate count unavailable: {exc}") from exc

    def check_and_increment(
        self,
        daily_cap: int,
        db_url: str | None = None,
        *,
        now: dt.datetime | None = None,
        consume: bool = True,
    ) -> bool:
        """Return True if today's UTC debate count is below daily_cap."""
        if daily_cap <= 0:
            return False
        day_str = self._utc_day(now)
        try:
            db_count = self._fetch_db_daily_count(day_str, db_url=db_url)
        except Exception:
            return False
        with self._lock:
            # Prune stale UTC days so memory stays bounded.
            for old_day in [d for d in self._counts if d != day_str]:
                del self._counts[old_day]
            mem_count = self._counts.get(day_str, 0)
            current = max(mem_count, db_count)
            if current >= daily_cap:
                return False
            if consume:
                self._counts[day_str] = current + 1
            return True

    def current_count(self, db_url: str | None = None, *, now: dt.datetime | None = None) -> int:
        day_str = self._utc_day(now)
        db_count = self._fetch_db_daily_count(day_str, db_url=db_url)
        with self._lock:
            return max(self._counts.get(day_str, 0), db_count)

    def reset(self) -> None:
        with self._lock:
            self._counts.clear()


@dataclass
class RateLimiter:
    """Combined per-key RPM/RPH sliding-window limiter and daily debate budget tracker."""

    config: AuthConfig | None = None
    window_limiter: SlidingWindowRateLimiter = field(default_factory=SlidingWindowRateLimiter)
    daily_tracker: DailyBudgetTracker = field(default_factory=DailyBudgetTracker)
    _debate_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def check_request_limit(self, key_id: str, limit_rpm: int | None = None, *, now: float | None = None) -> bool:
        """Enforce per-key requests per minute (60s window)."""
        rpm = limit_rpm if limit_rpm is not None else (self.config.rate_limit_rpm if self.config else 60)
        return self.window_limiter.check_request_limit(key_id, rpm, now=now)

    def check_debate_limit(
        self,
        key_id: str,
        limit_rph: int | None = None,
        daily_cap: int | None = None,
        db_url: str | None = None,
        *,
        now: float | None = None,
        utc_now: dt.datetime | None = None,
    ) -> bool:
        """Enforce per-key hourly debate limit (3600s) and global UTC daily cap atomically."""
        rph = limit_rph if limit_rph is not None else (self.config.debate_rate_limit_rph if self.config else 10)
        cap = daily_cap if daily_cap is not None else (self.config.daily_debate_cap if self.config else 100)
        effective_db_url = db_url if db_url is not None else (self.config.db_url if self.config else None)

        with self._debate_lock:
            if not self.window_limiter.check(key_id, rph, window_seconds=3600, now=now, consume=False):
                return False
            if not self.daily_tracker.check_and_increment(
                cap, db_url=effective_db_url, now=utc_now, consume=False
            ):
                return False
            # Both checks passed; commit both counters.
            self.window_limiter.check(key_id, rph, window_seconds=3600, now=now, consume=True)
            self.daily_tracker.check_and_increment(
                cap, db_url=effective_db_url, now=utc_now, consume=True
            )
            return True
