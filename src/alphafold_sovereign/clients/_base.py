# SPDX-License-Identifier: Apache-2.0
# Copyright 2024-2026 Santiago Maniches
"""Async HTTP base client used by every upstream-API wrapper.

Every upstream client inherits from ``BaseAsyncClient``. The base class
wires together:

- ``httpx.AsyncClient`` (HTTP/2, connection pooling, keep-alive)
- ``tenacity`` exponential back-off with full jitter
- ``aiolimiter`` token-bucket rate limiting, one bucket per upstream
- A small circuit breaker (CLOSED / OPEN / HALF_OPEN) with a
  configurable cooldown, one per upstream
- Structured logging via ``structlog`` (request-id propagation)
- An outbound-host allow-list that blocks all egress when
  ``ALPHAFOLD_OFFLINE=1`` is set (raising ``AirGapError`` before a
  socket is opened)
- A per-client origin guard that rejects cross-origin requests and redirects
- A ``_sha256`` static helper available to callers for content hashing
  (not invoked automatically on responses)

The rate limiter and the circuit breaker belong to the upstream, not to a
client object: every client of one upstream in one event loop uses the same
pair. A tool opens its own client for each call, so per-object state would
let concurrent calls multiply the configured rate and would forget the
failures of earlier calls.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, TypeVar
from urllib.parse import urlsplit

import httpx
import structlog
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from alphafold_sovereign import __version__

try:
    from aiolimiter import AsyncLimiter
except ImportError:  # pragma: no cover
    AsyncLimiter = None  # type: ignore[assignment,misc]

logger = structlog.get_logger(__name__)

# Bound to ``BaseAsyncClient`` so ``async with EnsemblClient() as c`` (and the
# ``session()`` helper) yields the concrete subclass rather than the base type.
# Keep TypeVar-based subclass typing for explicit compatibility with callers.
_T = TypeVar("_T", bound="BaseAsyncClient")

# ---------------------------------------------------------------------------
# Air-gap mode: if set, ALL outbound requests are refused before a socket
# is opened.  This is the hard enforcement of sovereign / offline operation.
# ---------------------------------------------------------------------------
_OFFLINE_MODE: bool = os.environ.get("ALPHAFOLD_OFFLINE", "").lower() in {
    "1",
    "true",
    "yes",
}

# Domains always allowed even in offline mode (e.g. localhost, Vault).
# Hostnames are case-insensitive, so normalise the allow-list once at import.
_ALWAYS_ALLOWED: frozenset[str] = frozenset(
    h.strip().lower() for h in os.environ.get("ALPHAFOLD_ALLOW_HOSTS", "").split(",")
) - {""}

_USER_AGENT = (
    f"alphafold-sovereign-mcp/{__version__} (+https://github.com/smaniches/alphafold-sovereign-mcp)"
)


class CircuitState(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitBreaker:
    """Simple circuit breaker, one per upstream.

    An asyncio lock serialises its state changes between tasks of one event
    loop; it is not meant to be shared between threads.
    """

    failure_threshold: int = 5
    cooldown_seconds: float = 60.0
    probe_timeout: float = 10.0

    _failures: int = field(default=0, init=False)
    _state: CircuitState = field(default=CircuitState.CLOSED, init=False)
    _opened_at: float = field(default=0.0, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def record_success(self) -> None:
        async with self._lock:
            self._failures = 0
            self._state = CircuitState.CLOSED

    async def record_failure(self) -> None:
        async with self._lock:
            self._failures += 1
            if self._failures >= self.failure_threshold:
                self._state = CircuitState.OPEN
                self._opened_at = time.monotonic()
                logger.warning(
                    "circuit_opened",
                    failures=self._failures,
                    cooldown=self.cooldown_seconds,
                )

    async def allow_request(self) -> bool:
        async with self._lock:
            if self._state == CircuitState.CLOSED:
                return True
            elapsed = time.monotonic() - self._opened_at
            if elapsed >= self.cooldown_seconds:
                self._state = CircuitState.HALF_OPEN
                logger.info("circuit_half_open", elapsed=round(elapsed, 1))
                return True
            return False


@dataclass
class UpstreamConfig:
    """Per-upstream configuration injected into ``BaseAsyncClient``."""

    base_url: str
    calls_per_second: float = 5.0
    """Token-bucket rate in requests per second, shared by every client of the upstream."""
    max_retries: int = 3
    min_wait: float = 1.0
    max_wait: float = 30.0
    timeout: float = 30.0
    """Total request timeout in seconds."""
    headers: dict[str, str] = field(default_factory=dict)
    verify_ssl: bool = True


class UpstreamError(Exception):
    """Raised when an upstream API returns a non-retryable error."""

    def __init__(self, upstream: str, status: int, message: str) -> None:
        self.upstream = upstream
        self.status = status
        super().__init__(f"{upstream} HTTP {status}: {message}")


class AirGapError(Exception):
    """Raised when a network call is attempted in offline mode."""


class UpstreamOriginError(Exception):
    """Raised before dispatch when a request leaves its configured origin."""


class CircuitOpenError(Exception):
    """Raised when the circuit breaker is OPEN for the target upstream."""


@dataclass
class _UpstreamControls:
    """The circuit breaker of one upstream and its rate limiters, by rate."""

    circuit: CircuitBreaker = field(default_factory=CircuitBreaker)
    limiters: dict[float, Any] = field(default_factory=dict)


# Per event loop, then per upstream (name and origin). Keyed by the loop
# because the breaker's lock and the limiter's waiters belong to one loop; a
# loop that is closed and collected takes its entries with it. A server runs
# one loop, so in practice this is one set of controls per process.
_SHARED_CONTROLS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[tuple[str, tuple[str, str, int | None]], _UpstreamControls],
] = weakref.WeakKeyDictionary()


def _new_limiter(calls_per_second: float) -> Any:
    """A token bucket for ``calls_per_second``, or ``None`` without aiolimiter."""
    return AsyncLimiter(calls_per_second, 1.0) if AsyncLimiter is not None else None


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    """Return the normalized RFC origin components used by HTTPX URLs."""
    return url.scheme.lower(), url.host.lower(), url.port


def _origin_label(origin: tuple[str, str, int | None]) -> str:
    """Render an origin without path/query data that could contain secrets."""
    scheme, host, port = origin
    port_suffix = f":{port}" if port is not None else ""
    return f"{scheme}://{host}{port_suffix}"


def _is_retryable(exc: BaseException) -> bool:
    """Return True for transient failures worth retrying."""
    if isinstance(exc, httpx.TimeoutException):
        return True
    if isinstance(exc, httpx.NetworkError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in {429, 500, 502, 503, 504}
    return False


class BaseAsyncClient:
    """
    Production async HTTP client base class.

    Subclasses define ``upstream_name``, ``config``, and implement
    their own query methods using ``_get``, ``_post``, or ``_graphql``.

    Usage::

        class MONDOClient(BaseAsyncClient):
            upstream_name = "mondo"
            config = UpstreamConfig(
                base_url="https://www.ebi.ac.uk/ols4/api",
                calls_per_second=3.0,
            )

            async def lookup(self, term_id: str) -> dict[str, Any]:
                return await self._get(f"/terms?id={term_id}&ontology=mondo")
    """

    upstream_name: str = "upstream"
    config: UpstreamConfig = UpstreamConfig(base_url="http://localhost")

    def __init__(self, *, request_id: str = "") -> None:
        self._request_id = request_id
        self._client: httpx.AsyncClient | None = None
        self._configured_origin = _origin(httpx.URL(self.config.base_url))
        self._circuit: CircuitBreaker
        self._limiter: AsyncLimiter | None
        self._circuit, self._limiter = self._shared_controls()
        self._log = logger.bind(
            upstream=self.upstream_name,
            request_id=request_id,
        )

    def _shared_controls(self) -> tuple[CircuitBreaker, Any]:
        """The circuit breaker and rate limiter of this client's upstream.

        Every client of one upstream (``upstream_name`` and origin) created in
        one event loop gets the same breaker, so failures count across tool
        calls, and the same limiter for each configured rate, so concurrent
        calls share ``calls_per_second``. A client created outside a running
        event loop has nothing to share with and gets its own.
        """
        rate = self.config.calls_per_second
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return CircuitBreaker(), _new_limiter(rate)
        upstreams = _SHARED_CONTROLS.setdefault(loop, {})
        controls = upstreams.setdefault(
            (self.upstream_name, self._configured_origin), _UpstreamControls()
        )
        if rate not in controls.limiters:
            controls.limiters[rate] = _new_limiter(rate)
        return controls.circuit, controls.limiters[rate]

    async def __aenter__(self: _T) -> _T:
        if self._client is not None:
            # Re-entering an open client must not orphan the existing pool.
            return self
        self._client = httpx.AsyncClient(
            base_url=self.config.base_url,
            headers={
                "User-Agent": _USER_AGENT,
                **self.config.headers,
            },
            timeout=self.config.timeout,
            verify=self.config.verify_ssl,
            http2=True,
            follow_redirects=True,
            event_hooks={"request": [self._enforce_origin]},
            limits=httpx.Limits(
                max_keepalive_connections=10,
                max_connections=20,
                keepalive_expiry=30.0,
            ),
        )
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------
    # Core request helpers
    # ------------------------------------------------------------------

    async def _enforce_origin(self, request: httpx.Request) -> None:
        """Reject cross-origin requests and redirect hops before dispatch."""
        actual_origin = _origin(request.url)
        if actual_origin != self._configured_origin:
            raise UpstreamOriginError(
                f"{self.upstream_name} request escaped configured origin: "
                f"{_origin_label(actual_origin)}; expected "
                f"{_origin_label(self._configured_origin)}."
            )

    def _check_air_gap(self, url: str) -> None:
        """Raise AirGapError if offline mode is active and host not allowed."""
        if not _OFFLINE_MODE:
            return
        # ``hostname`` strips the port and IPv6 brackets and lower-cases.
        host = urlsplit(url).hostname or ""
        if host not in _ALWAYS_ALLOWED:
            raise AirGapError(
                f"Air-gap mode active: outbound request to '{host}' blocked. "
                "Set ALPHAFOLD_OFFLINE=0 or add to ALPHAFOLD_ALLOW_HOSTS."
            )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        extra_headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        if self._client is None:
            await self.__aenter__()
        assert self._client is not None  # narrow type for mypy after lazy init

        # ``path`` may be relative or an absolute URL on the configured origin.
        # AlphaFold DB, for example, advertises absolute ``/files/`` URLs on
        # the same origin as its JSON API. The request hook above re-checks the
        # origin immediately before every network dispatch, including redirects.
        full_url = str(self._client.base_url.join(path))
        self._check_air_gap(full_url)

        if not await self._circuit.allow_request():
            raise CircuitOpenError(f"Circuit open for {self.upstream_name}; retry after cooldown.")

        start = time.monotonic()
        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self.config.max_retries),
                wait=wait_exponential_jitter(
                    initial=self.config.min_wait,
                    max=self.config.max_wait,
                ),
                retry=retry_if_exception(_is_retryable),
                reraise=True,
            ):
                with attempt:
                    if self._limiter is not None:
                        async with self._limiter:
                            response = await self._client.request(
                                method,
                                path,
                                params=params,
                                json=json,
                                headers=extra_headers or {},
                            )
                    else:
                        response = await self._client.request(
                            method,
                            path,
                            params=params,
                            json=json,
                            headers=extra_headers or {},
                        )
                    if response.status_code in {429, 500, 502, 503, 504}:
                        self._log.warning(
                            "upstream_transient_error",
                            status=response.status_code,
                            attempt=attempt.retry_state.attempt_number,
                        )
                        response.raise_for_status()

        except httpx.HTTPStatusError as exc:
            await self._circuit.record_failure()
            raise UpstreamError(
                self.upstream_name,
                exc.response.status_code,
                exc.response.text[:200],
            ) from exc
        except httpx.TransportError:
            # Exhausted timeouts / connection failures must also trip the
            # breaker; the raw httpx exception is preserved for callers.
            await self._circuit.record_failure()
            raise

        if response.status_code >= 400:
            # Non-transient client errors (400/401/403/404/...) are upstream
            # failures, not data: never let an error body masquerade as a
            # successful JSON/bytes payload. The upstream is healthy, so the
            # breaker is not tripped.
            await self._circuit.record_success()
            raise UpstreamError(
                self.upstream_name,
                response.status_code,
                response.text[:200],
            )

        await self._circuit.record_success()
        self._log.debug(
            "upstream_ok",
            method=method,
            path=path,
            status=response.status_code,
            elapsed=round(time.monotonic() - start, 3),
        )
        return response

    async def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        response = await self._request("GET", path, params=params, extra_headers=extra_headers)
        try:
            return response.json()  # type: ignore[no-any-return]
        except Exception as exc:
            raise UpstreamError(
                self.upstream_name, response.status_code, f"JSON parse failed: {exc}"
            ) from exc

    async def _get_bytes(self, path: str, params: dict[str, Any] | None = None) -> bytes:
        response = await self._request("GET", path, params=params)
        return response.content

    async def _post(
        self,
        path: str,
        json: Any,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        response = await self._request("POST", path, json=json, extra_headers=extra_headers)
        try:
            return response.json()  # type: ignore[no-any-return]
        except Exception as exc:
            raise UpstreamError(
                self.upstream_name, response.status_code, f"JSON parse failed: {exc}"
            ) from exc

    async def _graphql(
        self, endpoint: str, query: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        """Execute a GraphQL query against an absolute endpoint path."""
        result: dict[str, Any] = await self._post(
            endpoint,
            json={"query": query, "variables": variables},
            extra_headers={"Content-Type": "application/json"},
        )
        if "errors" in result:
            raise UpstreamError(
                self.upstream_name,
                200,
                "; ".join(e.get("message", "?") for e in result["errors"]),
            )
        gql_data: dict[str, Any] = result.get("data") or {}
        return gql_data

    @staticmethod
    def _sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @asynccontextmanager
    async def session(self: _T) -> AsyncIterator[_T]:
        """Convenience context manager for explicit session lifetime."""
        async with self:
            yield self
