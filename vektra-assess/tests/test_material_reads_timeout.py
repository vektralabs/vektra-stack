"""The eligibility read is bounded as a whole (PR #231 review): a database await that stalls,
such as a pool acquire, ends in the ``timeout`` outcome instead of waiting for the pool."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

from vektra_assess.api.material_reads import TIMEOUT, ApiEligibilityReader


class _StalledEngine:
    """``begin()`` never hands out a connection, like an exhausted pool."""

    def begin(self) -> Any:
        engine = self

        class _Ctx:
            async def __aenter__(self) -> Any:
                engine.entered = True
                await asyncio.Event().wait()

            async def __aexit__(self, *exc: Any) -> None:
                return None

        return _Ctx()


async def test_a_stalled_connection_acquire_ends_in_timeout() -> None:
    seen: list[str] = []
    engine = _StalledEngine()
    reader = ApiEligibilityReader(
        engine, timeout_s=0.05, observe=lambda outcome, _s: seen.append(outcome)
    )
    read = await asyncio.wait_for(reader(uuid4(), uuid4()), 2)
    assert getattr(engine, "entered", False)
    assert not read.readable
    assert read.reason == TIMEOUT
    assert seen == [TIMEOUT]
