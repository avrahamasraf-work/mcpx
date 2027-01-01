"""Strict MCP-side concurrency serialization, token-bucket pacing, and FloodWait ledger.

Fits into MCPX as the anti-ban traffic controller for `servers/telegram/`,
serializing MTProto and web preview requests with `asyncio.Lock`, enforcing
per-bucket caps + jitter via non-blocking `asyncio.sleep`, and persisting cooldowns.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import random
import time
from typing import Any

from cache import TelegramCache
from models import RateLimitError, SERVER_NAME

logger = logging.getLogger(SERVER_NAME)

MAX_WAITERS = 4
INLINE_FLOOD_WAIT_MAX_SECONDS = 15.0


@dataclass(frozen=True)
class BucketPolicy:
    """Rate-limit policy for one Telegram call category."""

    name: str
    min_interval_seconds: float
    jitter_min_seconds: float
    jitter_max_seconds: float
    per_minute: int | None = None
    per_hour: int | None = None
    per_day: int | None = None


BUCKET_POLICIES: dict[str, BucketPolicy] = {
    "mtproto_global": BucketPolicy(
        name="mtproto_global",
        min_interval_seconds=1.5,
        jitter_min_seconds=0.3,
        jitter_max_seconds=1.0,
        per_minute=20,
        per_hour=250,
    ),
    "resolve_username": BucketPolicy(
        name="resolve_username",
        min_interval_seconds=4.0,
        jitter_min_seconds=0.5,
        jitter_max_seconds=1.5,
        per_minute=3,
        per_hour=25,
        per_day=80,
    ),
    "search": BucketPolicy(
        name="search",
        min_interval_seconds=2.5,
        jitter_min_seconds=0.4,
        jitter_max_seconds=1.2,
        per_minute=12,
        per_hour=120,
    ),
    "dialogs_refresh": BucketPolicy(
        name="dialogs_refresh",
        min_interval_seconds=300.0,
        jitter_min_seconds=0.0,
        jitter_max_seconds=0.0,
        per_hour=12,
    ),
    "web_preview": BucketPolicy(
        name="web_preview",
        min_interval_seconds=1.2,
        jitter_min_seconds=0.2,
        jitter_max_seconds=0.6,
        per_minute=25,
        per_hour=300,
    ),
}


def _utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


class RateLimiter:
    """Single-flight serialized rate limiter backed by persistent SQLite counters."""

    def __init__(self, cache: TelegramCache) -> None:
        self._cache = cache
        self._mtproto_lock = asyncio.Lock()
        self._web_lock = asyncio.Lock()
        self._mtproto_waiters = 0
        self._web_waiters = 0

    def _prune_window(self, timestamps: list[float], now: float) -> list[float]:
        cutoff = now - 86400.0
        return [ts for ts in timestamps if ts > cutoff]

    def _check_and_sleep_delay(self, bucket: str, now: float) -> tuple[float, list[float]]:
        policy = BUCKET_POLICIES[bucket]
        timestamps, cooldown_until = self._cache.load_rate_state(bucket)
        timestamps = self._prune_window(timestamps, now)

        if cooldown_until > now:
            remaining = cooldown_until - now
            if remaining > INLINE_FLOOD_WAIT_MAX_SECONDS:
                raise RateLimitError(
                    (
                        f"Telegram FloodWait cooldown active on '{bucket}' for "
                        f"{int(remaining) + 1}s (until {_utc_iso(cooldown_until)}). "
                        "Use cached results or anonymous t.me/s/ web preview tools in the meantime."
                    ),
                    bucket=bucket,
                    retry_after_seconds=remaining,
                    cooldown_until_utc=_utc_iso(cooldown_until),
                )
            return remaining, timestamps

        wait_needed = 0.0
        if timestamps:
            elapsed = now - timestamps[-1]
            if elapsed < policy.min_interval_seconds:
                wait_needed = max(wait_needed, policy.min_interval_seconds - elapsed)

        if policy.per_minute is not None:
            recent_min = [t for t in timestamps if t > now - 60.0]
            if len(recent_min) >= policy.per_minute:
                wait_needed = max(wait_needed, (recent_min[0] + 60.1) - now)

        if policy.per_hour is not None:
            recent_hr = [t for t in timestamps if t > now - 3600.0]
            if len(recent_hr) >= policy.per_hour:
                remaining_hr = (recent_hr[0] + 3600.0) - now
                raise RateLimitError(
                    f"Hourly rate cap ({policy.per_hour}/hr) reached for '{bucket}'. Retry in {int(remaining_hr) + 1}s.",
                    bucket=bucket,
                    retry_after_seconds=remaining_hr,
                    cooldown_until_utc=_utc_iso(now + remaining_hr),
                )

        if policy.per_day is not None:
            if len(timestamps) >= policy.per_day:
                remaining_day = (timestamps[0] + 86400.0) - now
                raise RateLimitError(
                    f"Daily safety cap ({policy.per_day}/day) reached for '{bucket}'. Retry in {int(remaining_day) + 1}s.",
                    bucket=bucket,
                    retry_after_seconds=remaining_day,
                    cooldown_until_utc=_utc_iso(now + remaining_day),
                )

        jitter = random.uniform(policy.jitter_min_seconds, policy.jitter_max_seconds)
        total_wait = wait_needed + jitter
        if total_wait > 25.0:
            raise RateLimitError(
                f"Rate budget temporarily saturated on '{bucket}'. Retry in {int(total_wait) + 1}s.",
                bucket=bucket,
                retry_after_seconds=total_wait,
                cooldown_until_utc=_utc_iso(now + total_wait),
            )
        return total_wait, timestamps

    def _record_call(self, bucket: str, now: float) -> None:
        timestamps, cooldown_until = self._cache.load_rate_state(bucket)
        timestamps = self._prune_window(timestamps, now)
        timestamps.append(now)
        self._cache.save_rate_state(bucket, timestamps, cooldown_until)

    @asynccontextmanager
    async def mtproto_slot(self, bucket: str) -> AsyncIterator[None]:
        """Serialize MTProto execution (concurrency=1) with global + bucket pacing."""
        if bucket not in BUCKET_POLICIES:
            raise ValueError(f"Unknown rate bucket: {bucket}")
        if self._mtproto_waiters >= MAX_WAITERS:
            raise RateLimitError(
                "Too many concurrent Telegram MTProto requests queued; wait a moment and retry.",
                bucket=bucket,
                retry_after_seconds=5.0,
            )

        self._mtproto_waiters += 1
        try:
            async with self._mtproto_lock:
                buckets = ["mtproto_global"] if bucket == "mtproto_global" else ["mtproto_global", bucket]
                max_wait = 0.0
                now = time.time()
                for b in buckets:
                    wait_sec, _ = self._check_and_sleep_delay(b, now)
                    max_wait = max(max_wait, wait_sec)

                if max_wait > 0:
                    await asyncio.sleep(max_wait)

                call_ts = time.time()
                for b in buckets:
                    self._record_call(b, call_ts)
                yield
        finally:
            self._mtproto_waiters = max(0, self._mtproto_waiters - 1)

    @asynccontextmanager
    async def web_slot(self) -> AsyncIterator[None]:
        """Serialize anonymous `t.me/s/` fetches to avoid Telegram's web throttle."""
        if self._web_waiters >= MAX_WAITERS:
            raise RateLimitError(
                "Too many concurrent web preview requests queued; wait a moment and retry.",
                bucket="web_preview",
                retry_after_seconds=3.0,
            )

        self._web_waiters += 1
        try:
            async with self._web_lock:
                now = time.time()
                wait_sec, _ = self._check_and_sleep_delay("web_preview", now)
                if wait_sec > 0:
                    await asyncio.sleep(wait_sec)
                self._record_call("web_preview", time.time())
                yield
        finally:
            self._web_waiters = max(0, self._web_waiters - 1)

    def record_flood_wait(self, bucket: str, seconds: int) -> float:
        """Persist FloodWait cooldown (plus jitter) into SQLite across restarts."""
        now = time.time()
        extra = random.uniform(1.0, 2.5)
        cooldown_until = now + max(1, int(seconds)) + extra

        targets = [bucket]
        if bucket != "mtproto_global" and seconds > 30:
            targets.append("mtproto_global")

        for target in targets:
            if target in BUCKET_POLICIES:
                timestamps, prev = self._cache.load_rate_state(target)
                timestamps = self._prune_window(timestamps, now)
                self._cache.save_rate_state(target, timestamps, max(prev, cooldown_until))

        logger.warning(
            "Recorded FloodWait bucket=%s wait_sec=%d cooldown_until=%s",
            bucket,
            seconds,
            _utc_iso(cooldown_until),
        )
        return cooldown_until

    def get_budget_status(self) -> dict[str, Any]:
        """Summarize remaining minute/hour/day quotas and active cooldowns."""
        now = time.time()
        status: dict[str, Any] = {}
        for name, policy in BUCKET_POLICIES.items():
            timestamps, cooldown_until = self._cache.load_rate_state(name)
            timestamps = self._prune_window(timestamps, now)
            entry: dict[str, Any] = {
                "cooldown_active": cooldown_until > now,
                "cooldown_remaining_seconds": round(max(0.0, cooldown_until - now), 1),
                "used_last_minute": sum(1 for t in timestamps if t > now - 60.0),
                "used_last_hour": sum(1 for t in timestamps if t > now - 3600.0),
                "used_last_day": len(timestamps),
            }
            if policy.per_minute is not None:
                entry["limit_per_minute"] = policy.per_minute
            if policy.per_hour is not None:
                entry["limit_per_hour"] = policy.per_hour
            if policy.per_day is not None:
                entry["limit_per_day"] = policy.per_day
            status[name] = entry
        return status
