"""Regression (verify-fixes, 3.4.0): an event stream never sends any PART of the bearer.

The 3.4.0 fix compared each chunk with the tail of the previous one, so it caught
a bearer split in two, but only AFTER the first half had already been yielded to
the browser. Measured against the real Pizza Bot router (Hono 4.13.7): 18 of 36
bearer characters reached the browser for a two-chunk split, 35 of 36 for a
one-byte drip. These tests drive ``_relay`` with the bytes a real upstream
would send, split at every position, and assert on what the browser receives.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from dashboard import pizza

TOKEN = "SIDECAR-BEARER-relay-split-0123456789abcdef"


class _Resp:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.fp = object()

    def isclosed(self) -> bool:
        return not self._chunks

    def read1(self, _n: int) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    def close(self) -> None:
        self._chunks = []


class _Up:
    def __init__(self, chunks: list[bytes]) -> None:
        self.resp = _Resp(chunks)
        self.sock = None

    def shutdown(self) -> None:
        self.resp.close()

    def close(self) -> None:
        self.resp.close()


class _Browser:
    async def is_disconnected(self) -> bool:
        return False


def _received(chunks: list[bytes], token: str = TOKEN) -> bytes:
    async def go() -> bytes:
        out = b""
        async for piece in pizza._relay(_Browser(), _Up(chunks), pizza._token_forms(token)):
            out += piece
        return out
    return asyncio.run(go())


def _longest_prefix(got: bytes, form: bytes) -> int:
    return max(n for n in range(len(form) + 1) if form[:n] in got)


@pytest.mark.parametrize("form", [TOKEN.encode(), json.dumps(TOKEN)[1:-1].encode()])
@pytest.mark.parametrize("cut", range(1, len(TOKEN)))
def test_bearer_split_at_any_point_sends_no_prefix(form, cut):
    payload = b"data: hello\n\ndata: " + form + b"\n\n"
    at = payload.index(form) + cut
    got = _received([payload[:at], payload[at:]])
    assert got.startswith(b"data: hello\n\n")          # control: the stream did flow
    assert _longest_prefix(got, form) < 4, got           # no meaningful part of the bearer


def test_bearer_dripped_one_byte_at_a_time_sends_no_prefix():
    payload = b"data: " + TOKEN.encode() + b"\n\n"
    got = _received([payload[i:i + 1] for i in range(len(payload))])
    assert _longest_prefix(got, TOKEN.encode()) < 4, got


def test_stream_ending_on_a_bearer_prefix_drops_it():
    got = _received([b"data: ok\n\n", b"data: " + TOKEN[:-1].encode()])
    assert got == b"data: ok\n\ndata: "


def test_ordinary_events_are_relayed_whole_and_in_order():
    events = [b"data: one\n\n", b"event: tick\ndata: 2\n\n", b": heartbeat\n\n"]
    assert _received(events) == b"".join(events)


def test_held_prefix_is_released_when_the_next_chunk_proves_it_is_not_the_bearer():
    lookalike = TOKEN[:12]
    got = _received([b"data: " + lookalike.encode(), b"-not-the-bearer\n\n"])
    assert got == b"data: " + lookalike.encode() + b"-not-the-bearer\n\n"
