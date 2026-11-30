"""The flag body is read under the session row lock, so it is read within a bound
(PR #230 review): a client that sends the headers and withholds the body gets a 400."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import pytest
from fastapi import HTTPException

from vektra_assess.api.flag import read_flag_body


class _Request:
    def __init__(self, chunks: list[bytes] | None) -> None:
        self.headers: dict[str, str] = {}
        self._chunks = chunks

    async def stream(self) -> AsyncIterator[bytes]:
        if self._chunks is None:
            await asyncio.Event().wait()  # headers sent, body withheld
        for c in self._chunks or []:
            yield c


async def test_a_withheld_body_is_a_400_within_the_bound() -> None:
    with pytest.raises(HTTPException) as exc:
        await asyncio.wait_for(read_flag_body(_Request(None), timeout_s=0.05), 2)  # type: ignore[arg-type]
    assert exc.value.status_code == 400
    assert "body_timeout" in json.dumps(exc.value.detail)


async def test_a_timely_body_is_read() -> None:
    body = await read_flag_body(_Request([b'{"rating": "up"}']))  # type: ignore[arg-type]
    assert body.rating == "up"
