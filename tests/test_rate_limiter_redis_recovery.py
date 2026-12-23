"""A Redis outage must not switch the shared rate limits off for good."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.security import rate_limiter


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_the_limiter_goes_back_to_redis_after_an_outage(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(rate_limiter.time, "monotonic", lambda: clock[0])
    store = AsyncMock(side_effect=RedisConnectionError("down"))
    monkeypatch.setattr(rate_limiter.rate_limit_store, "acquire_slot", store)
    limiter = rate_limiter.SimpleRateLimiter(2, 600, redis_client=object())

    # The outage is covered by this process's own count, without asking
    # Redis (and waiting for it to time out) on every request.
    assert [(await limiter.check("a"))[0] for _ in range(3)] == [True, True, False]
    assert store.await_count == 1

    clock[0] += rate_limiter._REDIS_RETRY_SECONDS + 1
    assert (await limiter.check("a"))[0] is False
    assert store.await_count == 2

    store.side_effect = None
    store.return_value = (True, None)
    clock[0] += rate_limiter._REDIS_RETRY_SECONDS + 1
    assert await limiter.check("b") == (True, None)
    assert await limiter.check("b") == (True, None)
    assert store.await_count == 4
