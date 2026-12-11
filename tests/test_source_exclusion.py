# SPDX-License-Identifier: Apache-2.0
# Copyright 2024-2026 Santiago Maniches and TOPOLOGICA LLC
"""Source exclusion: ``ALPHAFOLD_DISABLE_SOURCES`` and the DisGeNET key gate.

Three properties are tested, each at the layer that owns it:

- ``clients/_base.py``: an excluded upstream is refused before an HTTP
  client exists, whichever tool or caller asks.
- ``tools/precision_medicine.py``: the two tools that use DisGeNET do not
  query it when it is excluded or has no key, report why, and leave it out
  of ``data_sources`` and the provenance stamp.
- ``server/stdio.py``: the server does not start on a name it cannot exclude.

Every upstream is mocked; the DisGeNET rows are fabricated.
"""

from __future__ import annotations

import importlib
import importlib.util as _util
import json
import pkgutil
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastmcp import Client

import alphafold_sovereign.clients as clients_package
from alphafold_sovereign.clients import _base
from alphafold_sovereign.clients._base import (
    DISABLEABLE_SOURCES,
    AirGapError,
    BaseAsyncClient,
    SourceDisabledError,
    UpstreamConfig,
    is_source_disabled,
    source_id,
    unsupported_disabled_sources,
)
from alphafold_sovereign.clients.disgenet import DisGeNETClient
from alphafold_sovereign.server import stdio
from alphafold_sovereign.server.app import mcp
from alphafold_sovereign.tools import precision_medicine as pm

if TYPE_CHECKING:
    import respx

_DISGENET_ROW = {"disease_name": "synthetic disease", "disease_id": "C0000000", "score": 0.6}


class _DemoClient(BaseAsyncClient):
    upstream_name = "Demo Source / v2"
    config = UpstreamConfig(base_url="https://demo.test", max_retries=1)


def _exec_fresh_base_module() -> Any:
    """Execute ``_base`` into a fresh module object, leaving the canonical one alone."""
    spec = _util.find_spec("alphafold_sovereign.clients._base")
    assert spec is not None
    assert spec.loader is not None
    fresh = _util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    return fresh


def _never_called() -> Any:
    raise AssertionError("a DisGeNET client was requested for an excluded source")


# ---------------------------------------------------------------------------
# Identifier and configuration parsing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("upstream_name", "expected"),
    [
        ("disgenet", "disgenet"),
        (" DisGeNET ", "disgenet"),
        ("AlphaFold DB", "alphafold_db"),
        ("PDBe / IUCr literature", "pdbe_iucr_literature"),
        ("open_targets", "open_targets"),
        ("", ""),
        (" , ", ""),
    ],
)
def test_source_id_normalisation(upstream_name: str, expected: str) -> None:
    assert source_id(upstream_name) == expected


def test_every_client_has_a_distinct_nonempty_source_id() -> None:
    """Two clients sharing an identifier could not be excluded separately."""
    for module in pkgutil.iter_modules(clients_package.__path__):
        importlib.import_module(f"{clients_package.__name__}.{module.name}")
    shipped = [
        cls
        for cls in BaseAsyncClient.__subclasses__()
        if cls.__module__.startswith("alphafold_sovereign.")
    ]
    identifiers = [source_id(cls.upstream_name) for cls in shipped]
    assert len(shipped) >= 11
    assert all(identifiers)
    assert len(set(identifiers)) == len(identifiers)
    # Every source that may be excluded is a shipped client.
    assert set(identifiers) >= DISABLEABLE_SOURCES


def test_disable_sources_env_is_normalised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALPHAFOLD_DISABLE_SOURCES", " DisGeNET , ,AlphaFold DB,")
    fresh = _exec_fresh_base_module()
    assert frozenset({"disgenet", "alphafold_db"}) == fresh._DISABLED_SOURCES
    assert fresh.is_source_disabled("disgenet") is True
    assert fresh.is_source_disabled("chembl") is False
    assert fresh.unsupported_disabled_sources() == ["alphafold_db"]


@pytest.mark.parametrize("value", [None, "", " , ,"])
def test_disable_sources_env_empty_excludes_nothing(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("ALPHAFOLD_DISABLE_SOURCES", raising=False)
    else:
        monkeypatch.setenv("ALPHAFOLD_DISABLE_SOURCES", value)
    fresh = _exec_fresh_base_module()
    assert frozenset() == fresh._DISABLED_SOURCES
    assert fresh.unsupported_disabled_sources() == []


def test_unsupported_disabled_sources(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgenet"}))
    assert unsupported_disabled_sources() == []
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgnet", "disgenet", "chembl"}))
    assert unsupported_disabled_sources() == ["chembl", "disgnet"]


# ---------------------------------------------------------------------------
# Client guard
# ---------------------------------------------------------------------------


async def test_excluded_source_is_refused_before_a_client_exists(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"demo_source_v2"}))
    route = respx_mock.route(host="demo.test").mock(return_value=httpx.Response(200, json={}))
    client = _DemoClient()

    for call in (
        client._get("/a"),
        client._get_bytes("/b"),
        client._post("/c", json={}),
        client._graphql("/d", "{ x }", {}),
    ):
        with pytest.raises(SourceDisabledError, match="ALPHAFOLD_DISABLE_SOURCES"):
            await call

    assert route.called is False
    # No HTTP client, so no connection pool and no name lookup either.
    assert client._client is None


async def test_exclusion_takes_precedence_over_the_air_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"demo_source_v2"}))
    monkeypatch.setattr(_base, "_OFFLINE_MODE", True)
    monkeypatch.setattr(_base, "_ALWAYS_ALLOWED", frozenset())
    with pytest.raises(SourceDisabledError):
        await _DemoClient()._get("/a")


async def test_other_sources_are_not_affected(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgenet"}))
    route = respx_mock.get("https://demo.test/a").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    async with _DemoClient() as client:
        assert await client._get("/a") == {"ok": True}
    assert route.call_count == 1
    assert is_source_disabled("disgenet") is True
    assert is_source_disabled(_DemoClient.upstream_name) is False


async def test_air_gap_still_applies_to_sources_that_are_not_excluded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgenet"}))
    monkeypatch.setattr(_base, "_OFFLINE_MODE", True)
    monkeypatch.setattr(_base, "_ALWAYS_ALLOWED", frozenset())
    async with _DemoClient() as client:
        with pytest.raises(AirGapError):
            await client._get("/a")


async def test_disgenet_client_with_a_key_sends_nothing_when_excluded(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    """A configured key does not override the exclusion."""
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgenet"}))
    route = respx_mock.route(host="api.disgenet.com").mock(
        return_value=httpx.Response(200, json={"payload": [_DISGENET_ROW]})
    )
    client = DisGeNETClient(api_key="configured-key")
    with pytest.raises(SourceDisabledError):
        await client.gene_disease_associations("SYNTHX")
    with pytest.raises(SourceDisabledError):
        await client.disease_gene_associations("C0000000")
    assert route.called is False


def test_disgenet_has_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DISGENET_API_KEY", raising=False)
    assert DisGeNETClient().has_api_key is False
    assert DisGeNETClient(api_key="k").has_api_key is True
    monkeypatch.setenv("DISGENET_API_KEY", "from-env")
    assert DisGeNETClient().has_api_key is True


# ---------------------------------------------------------------------------
# Tool reporting
# ---------------------------------------------------------------------------


@pytest.fixture
def sources(monkeypatch: pytest.MonkeyPatch) -> dict[str, MagicMock]:
    """Mock every upstream; DisGeNET answers one fabricated row when it is asked."""
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset())
    clients: dict[str, MagicMock] = {}
    for name in ("ensembl", "clinvar", "gnomad", "disgenet", "opentargets", "chembl", "alphafold"):
        client = MagicMock()
        clients[name] = client
        monkeypatch.setattr(pm, f"_{name}", lambda value=client: value)
    clients["ensembl"].vep_hgvs = AsyncMock(return_value=[])
    clients["ensembl"].gene_lookup = AsyncMock(return_value={})
    clients["clinvar"].search_by_hgvs = AsyncMock(return_value=[])
    clients["clinvar"].search_gene = AsyncMock(return_value=[])
    clients["gnomad"].variant_frequencies = AsyncMock(return_value={})
    clients["gnomad"].gene_constraint = AsyncMock(return_value={})
    clients["disgenet"].gene_disease_associations = AsyncMock(return_value=[_DISGENET_ROW])
    clients["opentargets"].associated_diseases = AsyncMock(return_value=[])
    clients["opentargets"].resolve_target = AsyncMock(
        return_value={"ensembl_id": "ENSG_SYNTH", "symbol": "SYNTHX"}
    )
    clients["opentargets"].drug_count_and_tractability = AsyncMock(
        return_value={"drug_count": 0, "tractability_labels": []}
    )
    clients["chembl"].find_repurposable_drugs = AsyncMock(return_value=[])
    clients["chembl"].target_by_uniprot = AsyncMock(return_value=None)
    clients["alphafold"].alphamissense_score = AsyncMock(return_value=None)
    clients["alphafold"].get_prediction = AsyncMock(
        return_value={"entryId": "AF-SYNTH-F1", "globalMetricValue": 80.0}
    )
    return clients


async def _report() -> dict[str, Any]:
    return await pm.generate_variant_clinical_report(
        pm.VariantClinicalReportInput(hgvs="SYNTHX:c.42A>G")
    )


async def _dossier(depth: str = "standard") -> dict[str, Any]:
    return await pm.synthesize_protein_dossier(
        pm.ProteinDossierInput(uniprot_id="P38398", gene_symbol="SYNTHX", depth=depth)
    )


def _use_keyless_disgenet(monkeypatch: pytest.MonkeyPatch) -> DisGeNETClient:
    """Replace the DisGeNET mock with a real client that has no key."""
    monkeypatch.delenv("DISGENET_API_KEY", raising=False)
    client = DisGeNETClient()
    monkeypatch.setattr(pm, "_disgenet", lambda: client)
    return client


def test_disgenet_exclusion_states(
    sources: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Queried: a real client with a key and no exclusion.
    keyed = DisGeNETClient(api_key="k")
    monkeypatch.setattr(pm, "_disgenet", lambda: keyed)
    assert pm._disgenet_exclusion() is None
    # No key: skipped.
    _use_keyless_disgenet(monkeypatch)
    assert pm._disgenet_exclusion() == "skipped_no_api_key"
    # Excluded: reported as such without creating a client, key or not.
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgenet"}))
    monkeypatch.setattr(pm, "_disgenet", _never_called)
    assert pm._disgenet_exclusion() == "disabled"


async def test_report_queries_disgenet_when_configured(sources: dict[str, MagicMock]) -> None:
    report = await _report()
    sources["disgenet"].gene_disease_associations.assert_awaited_once()
    assert report["data_sources_status"]["disgenet"] == "ok"
    assert report["disease_associations"]["disgenet_top_associations"] == [_DISGENET_ROW]
    assert report["data_sources"]["disgenet"] == "https://www.disgenet.com"


async def test_report_with_disgenet_excluded(
    sources: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgenet"}))
    monkeypatch.setattr(pm, "_disgenet", _never_called)

    report = await _report()

    sources["disgenet"].gene_disease_associations.assert_not_awaited()
    assert report["data_sources_status"]["disgenet"] == "disabled"
    assert report["disease_associations"]["disgenet_top_associations"] == []
    assert "disgenet" not in report["data_sources"]
    assert "disgenet" not in report["provenance"]
    # The other gene-level source is still asked and still reported.
    assert report["data_sources_status"]["open_targets"] == "skipped_no_gene_id"
    assert "open_targets" in report["data_sources"]
    assert _DISGENET_ROW["disease_name"] not in json.dumps(report)


async def test_report_without_a_disgenet_key_sends_no_request(
    sources: dict[str, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
) -> None:
    client = _use_keyless_disgenet(monkeypatch)
    route = respx_mock.route(host="api.disgenet.com").mock(
        return_value=httpx.Response(401, json={"error": "no key"})
    )

    report = await _report()

    assert route.called is False
    assert client._client is None
    assert report["data_sources_status"]["disgenet"] == "skipped_no_api_key"
    assert report["disease_associations"]["disgenet_top_associations"] == []
    assert "disgenet" not in report["data_sources"]


async def test_report_without_a_gene_symbol_keeps_the_plain_skip(
    sources: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No gene to query with is a different state from an excluded source."""
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgenet"}))
    monkeypatch.setattr(pm, "_disgenet", _never_called)
    report = await pm.generate_variant_clinical_report(
        pm.VariantClinicalReportInput(hgvs="NC_000001.11:g.42A>G")
    )
    assert report["gene_symbol"] is None
    assert report["data_sources_status"]["disgenet"] == "skipped"
    assert report["data_sources"]["disgenet"] == "https://www.disgenet.com"


async def test_dossier_queries_disgenet_when_configured(sources: dict[str, MagicMock]) -> None:
    dossier = await _dossier()
    sources["disgenet"].gene_disease_associations.assert_awaited_once()
    assert dossier["data_sources_status"]["disgenet"] == "ok"
    assert dossier["disgenet_detail"] == [_DISGENET_ROW]
    assert dossier["disease_associations"] == [
        {
            "disease_name": "synthetic disease",
            "disease_id": "C0000000",
            "ot_score": None,
            "disgenet_score": 0.6,
        }
    ]
    assert dossier["data_sources"]["disgenet"] == "https://www.disgenet.com"
    assert "disgenet=current" in dossier["provenance"]


async def test_dossier_with_disgenet_excluded(
    sources: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgenet"}))
    monkeypatch.setattr(pm, "_disgenet", _never_called)

    dossier = await _dossier()

    sources["disgenet"].gene_disease_associations.assert_not_awaited()
    assert dossier["data_sources_status"]["disgenet"] == "disabled"
    assert dossier["disgenet_detail"] == []
    assert dossier["disease_associations"] == []
    assert "disgenet" not in dossier["data_sources"]
    assert "disgenet" not in dossier["provenance"]
    assert _DISGENET_ROW["disease_name"] not in json.dumps(dossier, default=str)
    # The sources that are not excluded are still stamped.
    assert "open_targets" in dossier["data_sources"]
    assert "clinvar=current" in dossier["provenance"]
    assert dossier["data_sources_status"]["gene_constraint"] == "no_data"


async def test_dossier_without_a_disgenet_key_sends_no_request(
    sources: dict[str, MagicMock],
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
) -> None:
    client = _use_keyless_disgenet(monkeypatch)
    route = respx_mock.route(host="api.disgenet.com").mock(
        return_value=httpx.Response(401, json={"error": "no key"})
    )

    dossier = await _dossier(depth="brief")

    assert route.called is False
    assert client._client is None
    assert dossier["data_sources_status"]["disgenet"] == "skipped_no_api_key"
    assert "disgenet_detail" not in dossier  # brief depth carries no detail block
    assert "disgenet" not in dossier["data_sources"]
    assert "disgenet" not in dossier["provenance"]


async def test_excluded_disgenet_is_reported_over_the_mcp_protocol(
    sources: dict[str, MagicMock], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exclusion is visible to an MCP client, not only to a Python caller."""
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgenet"}))
    monkeypatch.setattr(pm, "_disgenet", _never_called)

    async with Client(mcp) as client:
        result = await client.call_tool(
            "generate_variant_clinical_report",
            {"params": {"hgvs": "SYNTHX:c.42A>G"}},
            raise_on_error=False,
        )

    assert result.is_error is False
    report = json.loads(result.content[0].text.split("\n\n---", 1)[0])
    assert report["data_sources_status"]["disgenet"] == "disabled"
    assert "disgenet" not in report["data_sources"]


# ---------------------------------------------------------------------------
# Server start-up
# ---------------------------------------------------------------------------


class _StubServer:
    ran = False

    def run(self) -> None:
        type(self).ran = True


@pytest.fixture
def startup(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Run ``run_stdio`` without a transport, capturing the start log entry."""
    captured: dict[str, Any] = {}
    _StubServer.ran = False
    monkeypatch.setattr(stdio.logger, "info", lambda event, **kw: captured.update(kw, event=event))
    monkeypatch.setattr(stdio, "_build_server", _StubServer)
    monkeypatch.setattr(stdio, "_seed_kg_at_startup", lambda: None)
    monkeypatch.delenv("ALPHAFOLD_OFFLINE", raising=False)
    return captured


def test_server_starts_and_logs_the_excluded_sources(
    startup: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset({"disgenet"}))
    stdio.run_stdio()
    assert startup["event"] == "alphafold_sovereign.server.start"
    assert startup["disabled_sources"] == ["disgenet"]
    assert _StubServer.ran is True


def test_server_logs_no_excluded_sources_by_default(
    startup: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset())
    stdio.run_stdio()
    assert startup["disabled_sources"] == []
    assert _StubServer.ran is True


@pytest.mark.parametrize("names", [{"disgnet"}, {"disgenet", "chembl"}, {"alphafold_db"}])
def test_server_refuses_to_start_on_a_name_it_cannot_exclude(
    startup: dict[str, Any], monkeypatch: pytest.MonkeyPatch, names: set[str]
) -> None:
    monkeypatch.setattr(_base, "_DISABLED_SOURCES", frozenset(names))
    with pytest.raises(SystemExit) as stopped:
        stdio.run_stdio()
    message = str(stopped.value)
    for name in names - DISABLEABLE_SOURCES:
        assert name in message
    assert "disgenet" in message  # the message lists what can be excluded
    assert "did not start" in message
    assert startup == {}
    assert _StubServer.ran is False
