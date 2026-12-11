# SPDX-License-Identifier: Apache-2.0
# Copyright 2024-2026 Santiago Maniches
"""Each upstream has one circuit breaker and one rate limiter per event loop.

Tools open a new client for every call. While each client carried its own
breaker and token bucket, the failures of earlier calls were forgotten, so a
failing upstream was called again in full on every tool call, and concurrent
calls each got the whole configured rate.
"""

from __future__ import annotations

import asyncio
import gc
import weakref
from typing import TYPE_CHECKING

import httpx
import pytest
from aiolimiter import AsyncLimiter
from fastmcp.exceptions import ToolError

from alphafold_sovereign.clients import _base
from alphafold_sovereign.clients._base import (
    BaseAsyncClient,
    CircuitBreaker,
    CircuitOpenError,
    CircuitState,
    UpstreamConfig,
    UpstreamError,
)
from alphafold_sovereign.tools.disease import HPOTermInput, lookup_phenotype

if TYPE_CHECKING:
    import respx

_ORIGIN = "https://shared.test"
_THRESHOLD = CircuitBreaker().failure_threshold


def _config(base_url: str = _ORIGIN, rate: float = 4.0) -> UpstreamConfig:
    return UpstreamConfig(
        base_url=base_url,
        calls_per_second=rate,
        max_retries=2,
        min_wait=0.0,
        max_wait=0.0,
        timeout=5.0,
    )


class _AlphaClient(BaseAsyncClient):
    upstream_name = "alpha"
    config = _config()


class _AlphaFasterClient(BaseAsyncClient):
    """The same upstream and origin as ``_AlphaClient``, at another rate."""

    upstream_name = "alpha"
    config = _config(rate=8.0)


class _AlphaElsewhereClient(BaseAsyncClient):
    """The same upstream name as ``_AlphaClient``, at another origin."""

    upstream_name = "alpha"
    config = _config(base_url="https://elsewhere.test")


class _BetaClient(BaseAsyncClient):
    """Another upstream on the same origin as ``_AlphaClient``."""

    upstream_name = "beta"
    config = _config()


class _RecordingLimiter:
    """Stands in for ``aiolimiter.AsyncLimiter`` and admits every request."""

    def __init__(self, max_rate: float, time_period: float) -> None:
        self.max_rate = max_rate
        self.time_period = time_period

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_: object) -> None:
        return None


@pytest.fixture
def made_limiters(monkeypatch: pytest.MonkeyPatch) -> list[_RecordingLimiter]:
    """Record every token bucket the clients create."""
    made: list[_RecordingLimiter] = []

    def _make(max_rate: float, time_period: float) -> _RecordingLimiter:
        limiter = _RecordingLimiter(max_rate, time_period)
        made.append(limiter)
        return limiter

    monkeypatch.setattr(_base, "AsyncLimiter", _make)
    return made


async def _build_alpha() -> tuple[CircuitBreaker, object]:
    client = _AlphaClient()
    return client._circuit, client._limiter


# ---------------------------------------------------------------------------
# Who shares what
# ---------------------------------------------------------------------------


async def test_clients_of_one_upstream_share_breaker_and_limiter(
    made_limiters: list[_RecordingLimiter],
) -> None:
    first, second = _AlphaClient(), _AlphaClient()

    assert first._circuit is second._circuit
    assert first._limiter is second._limiter
    assert [(b.max_rate, b.time_period) for b in made_limiters] == [(4.0, 1.0)]


async def test_other_upstreams_and_origins_keep_their_own_controls(
    made_limiters: list[_RecordingLimiter],
) -> None:
    clients = (_AlphaClient(), _BetaClient(), _AlphaElsewhereClient())

    assert len({id(client._circuit) for client in clients}) == 3
    assert len({id(client._limiter) for client in clients}) == 3
    assert len(made_limiters) == 3


async def test_another_rate_gets_its_own_bucket_but_the_same_breaker(
    made_limiters: list[_RecordingLimiter],
) -> None:
    slow, fast, slow_again = _AlphaClient(), _AlphaFasterClient(), _AlphaClient()

    assert slow._circuit is fast._circuit
    assert slow._limiter is not fast._limiter
    assert slow_again._limiter is slow._limiter
    assert sorted(b.max_rate for b in made_limiters) == [4.0, 8.0]


def test_a_client_built_outside_an_event_loop_keeps_its_own_controls(
    made_limiters: list[_RecordingLimiter],
) -> None:
    first, second = _AlphaClient(), _AlphaClient()

    assert first._circuit is not second._circuit
    assert first._limiter is not second._limiter
    assert len(made_limiters) == 2


def test_event_loops_do_not_share_controls() -> None:
    controls = []
    for _ in range(2):
        loop = asyncio.new_event_loop()
        try:
            controls.append(loop.run_until_complete(_build_alpha()))
        finally:
            loop.close()

    assert controls[0][0] is not controls[1][0]


def test_a_closed_event_loop_takes_its_controls_with_it() -> None:
    gc.collect()
    before = len(_base._SHARED_CONTROLS)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_build_alpha())
        assert len(_base._SHARED_CONTROLS) == before + 1
    finally:
        loop.close()
    loop_ref = weakref.ref(loop)
    del loop
    gc.collect()

    assert loop_ref() is None
    assert len(_base._SHARED_CONTROLS) == before


# ---------------------------------------------------------------------------
# What sharing changes for callers
# ---------------------------------------------------------------------------


async def test_failures_of_earlier_clients_open_the_breaker_for_later_ones(
    respx_mock: respx.MockRouter,
) -> None:
    route = respx_mock.get(f"{_ORIGIN}/down").mock(return_value=httpx.Response(503))
    for _ in range(_THRESHOLD):
        async with _AlphaClient() as client:
            with pytest.raises(UpstreamError):
                await client._get("/down")
    sent = route.call_count
    assert sent == _THRESHOLD * _AlphaClient.config.max_retries

    async with _AlphaClient() as client:
        with pytest.raises(CircuitOpenError):
            await client._get("/down")
    assert route.call_count == sent


async def test_after_the_cooldown_a_new_client_probes_and_closes_the_breaker(
    respx_mock: respx.MockRouter,
) -> None:
    """Sharing the breaker does not lock an upstream out for good."""
    route = respx_mock.get(f"{_ORIGIN}/flaky").mock(return_value=httpx.Response(503))
    for _ in range(_THRESHOLD):
        async with _AlphaClient() as client:
            with pytest.raises(UpstreamError):
                await client._get("/flaky")
    breaker = _AlphaClient()._circuit
    assert breaker._state == CircuitState.OPEN

    breaker._opened_at -= breaker.cooldown_seconds  # the cooldown has passed
    route.mock(return_value=httpx.Response(200, json={"ok": True}))
    async with _AlphaClient() as client:
        assert await client._get("/flaky") == {"ok": True}
    assert _AlphaClient()._circuit._state == CircuitState.CLOSED


async def test_a_tool_stops_calling_an_upstream_that_keeps_failing(
    respx_mock: respx.MockRouter,
) -> None:
    """``lookup_phenotype`` opens a new HPO client on every call."""
    route = respx_mock.get(url__regex=r"^https://ontology\.jax\.org/api/hp/terms/").mock(
        return_value=httpx.Response(503)
    )
    params = HPOTermInput(hpo_id="HP:0001250", include_diseases=False)
    for _ in range(_THRESHOLD):
        with pytest.raises(ToolError, match="hpo_jax HTTP 503"):
            await lookup_phenotype(params)
    sent = route.call_count
    assert sent > 0

    with pytest.raises(ToolError, match="Circuit open for hpo_jax"):
        await lookup_phenotype(params)
    assert route.call_count == sent


async def test_clients_draw_on_one_token_bucket(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    """After four calls fill a bucket of four, a fifth client has to wait."""

    def _slow_refill(max_rate: float, _time_period: float) -> AsyncLimiter:
        # A real token bucket that refills over a minute instead of a second,
        # so the result does not depend on how fast the machine runs.
        return AsyncLimiter(max_rate, 60.0)

    monkeypatch.setattr(_base, "AsyncLimiter", _slow_refill)
    route = respx_mock.get(f"{_ORIGIN}/ok").mock(return_value=httpx.Response(200, json={}))
    for _ in range(4):
        async with _AlphaClient() as client:
            await client._get("/ok")

    async def _fifth_call() -> None:
        async with _AlphaClient() as client:
            await client._get("/ok")

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(_fifth_call(), timeout=0.2)
    assert route.call_count == 4
