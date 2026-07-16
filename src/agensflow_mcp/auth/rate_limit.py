"""In-memory per-API-key token bucket rate limiting.

Day 3 scope: process-local buckets. Multi-instance deployments (Week 2+
hosted) need a Redis-backed bucket; the interface is the same so the
swap is mechanical.

Limits are per-tier:
  Free:       5,000 routing calls/day, 5,000 record calls/day
  Pro:        unlimited (effectively — 1,000,000/day soft cap)
  Enterprise: no cap
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from fastapi import HTTPException, Request, status

# (calls, window_seconds) per tier.
_DAY = 86400
_TIER_LIMITS: dict[str, tuple[int, int]] = {
    "free": (5_000, _DAY),
    "pro": (1_000_000, _DAY),
    "enterprise": (10_000_000, _DAY),
}


@dataclass
class Bucket:
    capacity: int
    window_s: int
    # Token count (float for sub-token refill rates).
    tokens: float = 0.0
    last_refill: float = field(default_factory=time.monotonic)


# Per-(user_id, endpoint) buckets. Day 3 in-memory; Week-2 Redis.
_buckets: dict[tuple[int, str], Bucket] = {}


def _get_or_init(user_id: int, endpoint: str, tier: str) -> Bucket:
    key = (user_id, endpoint)
    if key not in _buckets:
        cap, window = _TIER_LIMITS.get(tier, _TIER_LIMITS["free"])
        _buckets[key] = Bucket(capacity=cap, window_s=window, tokens=float(cap))
    return _buckets[key]


def _refill(bucket: Bucket) -> None:
    now = time.monotonic()
    elapsed = now - bucket.last_refill
    if elapsed <= 0:
        return
    refill_rate = bucket.capacity / bucket.window_s  # tokens per second
    bucket.tokens = min(float(bucket.capacity), bucket.tokens + elapsed * refill_rate)
    bucket.last_refill = now


def check_rate(request: Request, user_id: int, tier: str, endpoint: str) -> None:
    """Consume one token or raise 429."""
    bucket = _get_or_init(user_id, endpoint, tier)
    # On tier change (e.g. Pro upgrade), resize the bucket.
    cap, window = _TIER_LIMITS.get(tier, _TIER_LIMITS["free"])
    if bucket.capacity != cap:
        # Preserve fractional fill ratio across resize.
        fill_ratio = bucket.tokens / max(1.0, float(bucket.capacity))
        bucket.capacity = cap
        bucket.window_s = window
        bucket.tokens = fill_ratio * float(cap)

    _refill(bucket)
    if bucket.tokens < 1.0:
        # How many seconds until 1 token is available?
        refill_rate = bucket.capacity / bucket.window_s
        retry_after = max(1, int((1.0 - bucket.tokens) / refill_rate))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"rate limit exceeded for tier={tier} endpoint={endpoint}",
            headers={"Retry-After": str(retry_after)},
        )
    bucket.tokens -= 1.0


def _reset_for_tests() -> None:
    """Test fixture helper. Not exported."""
    _buckets.clear()
