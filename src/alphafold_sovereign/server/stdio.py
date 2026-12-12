# SPDX-License-Identifier: Apache-2.0
# Copyright 2024-2026 Santiago Maniches
"""Stdio MCP transport entry-point.

Imports every ``tools/`` module so their ``@mcp.tool()`` decorators register
on the single shared FastMCP application, then runs it over stdio. This is
the transport used by Claude Desktop and other stdio-only MCP clients; a
Streamable HTTP transport is a roadmap item (see ``ARCHITECTURE.md``).
"""

from __future__ import annotations

import os
import sys

import structlog

# Redirect all structlog output to stderr so stdout carries only MCP
# JSON-RPC frames. Claude Desktop treats ANY non-JSON byte on stdout
# as a protocol error.
structlog.configure(logger_factory=structlog.PrintLoggerFactory(file=sys.stderr))

logger = structlog.get_logger(__name__)


def _build_server() -> object:
    """Import every tool module, then return the shared FastMCP application.

    All four tool modules (``precision_medicine``, ``structure_intelligence``,
    ``disease``, ``knowledge_graph_tools``) decorate the single ``mcp``
    instance defined in ``alphafold_sovereign.server.app``. Importing the
    modules here is a deliberate side-effecting import: it runs their
    ``@mcp.tool()`` decorators, populating the shared application's tool
    registry. The imports are deferred so module-level imports of
    ``server.stdio`` stay cheap.
    """
    from alphafold_sovereign.server.app import mcp  # noqa: PLC0415
    from alphafold_sovereign.tools import (  # noqa: F401, PLC0415
        disease,
        knowledge_graph_tools,
        precision_medicine,
        structure_intelligence,
    )

    return mcp


def run_stdio() -> None:
    """Boot the stdio MCP server.

    Honours ``ALPHAFOLD_OFFLINE`` (refuses every outbound call) and
    ``ALPHAFOLD_ALLOW_HOSTS`` (comma-separated allowlist for sovereign
    air-gap deployments).  Logs server start at INFO so operators can
    correlate against upstream tool-invocation logs.

    In offline mode FastMCP's own start-up update check is turned off
    first, so the process starts without a name lookup or a connection.

    ``ALPHAFOLD_DISABLE_SOURCES`` is checked before anything else: the
    server refuses to start when it names a source that cannot be excluded.
    """
    disabled_sources = _checked_disabled_sources()
    offline = os.environ.get("ALPHAFOLD_OFFLINE", "").lower() in {"1", "true", "yes"}
    logger.info(
        "alphafold_sovereign.server.start",
        transport="stdio",
        offline=offline,
        allow_hosts=os.environ.get("ALPHAFOLD_ALLOW_HOSTS", ""),
        disabled_sources=disabled_sources,
    )
    _seed_kg_at_startup()
    server = _build_server()
    if offline:
        _disable_framework_update_check()
    # FastMCP exposes ``.run()`` for synchronous stdio loop.
    server.run()  # type: ignore[attr-defined]


def _checked_disabled_sources() -> list[str]:
    """Return the sources excluded by ``ALPHAFOLD_DISABLE_SOURCES``, or stop.

    A name outside ``DISABLEABLE_SOURCES`` ends the process before the server
    starts. A misspelt name would otherwise exclude nothing while the operator
    believes the source is off.
    """
    from alphafold_sovereign.clients._base import (  # noqa: PLC0415
        _DISABLED_SOURCES,
        DISABLEABLE_SOURCES,
        unsupported_disabled_sources,
    )

    unsupported = unsupported_disabled_sources()
    if unsupported:
        raise SystemExit(
            "ALPHAFOLD_DISABLE_SOURCES names a source that cannot be excluded: "
            f"{', '.join(unsupported)}. Sources that can be excluded: "
            f"{', '.join(sorted(DISABLEABLE_SOURCES))}. The server did not start."
        )
    return sorted(_DISABLED_SOURCES)


def _disable_framework_update_check() -> None:
    """Stop FastMCP from asking PyPI for its latest release at start-up.

    FastMCP looks up its newest version on ``pypi.org`` while it prints the
    start-up banner. That request does not pass through the upstream clients,
    so the air gap cannot refuse it. Offline mode therefore overrides the
    FastMCP setting, including an explicit ``FASTMCP_CHECK_FOR_UPDATES``.

    FastMCP validates the assignment. A FastMCP release without this setting
    raises here, so the server does not start offline with a request it cannot
    rule out.
    """
    import fastmcp  # noqa: PLC0415

    fastmcp.settings.check_for_updates = "off"


def _seed_kg_at_startup() -> None:
    """Initialize the SQLite storage path without inserting example data.

    Retained for backwards compatibility and initial SQLite schema creation;
    representative biomedical rows are never inserted. The schema and any
    previously stored rows remain unchanged. Honours
    ``AFSMCP_DISABLE_KG_SEED`` and never blocks startup on failure.
    """
    import asyncio  # noqa: PLC0415

    from alphafold_sovereign.storage.knowledge_graph import KnowledgeGraph  # noqa: PLC0415

    if os.environ.get("AFSMCP_DISABLE_KG_SEED"):
        return

    async def _seed() -> None:
        async with KnowledgeGraph() as kg:
            await kg.seed_if_empty()

    try:
        asyncio.run(_seed())
    except Exception as exc:
        logger.warning("alphafold_sovereign.kg.seed_startup_failed", exc=str(exc))


__all__ = ["run_stdio"]
