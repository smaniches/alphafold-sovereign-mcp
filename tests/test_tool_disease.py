# SPDX-License-Identifier: Apache-2.0
# Copyright 2024-2026 Santiago Maniches and TOPOLOGICA LLC
"""Full-coverage tests for ``alphafold_sovereign.tools.disease``."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from alphafold_sovereign.clients import _base
from alphafold_sovereign.clients.hpo import DiseaseByPhenotype
from alphafold_sovereign.clients.opentargets import (
    AmbiguousTargetError,
    DiseaseNotFoundError,
    TargetNotFoundError,
)
from alphafold_sovereign.domain.disease import (
    DiseaseRecord,
    PathogenicityClass,
    PhenotypeAssociation,
    TargetEvidenceScore,
)
from alphafold_sovereign.server.app import mcp
from alphafold_sovereign.tools.disease import (
    COMMON_DISEASE_ROOTS,
    CommonDiseaseInput,
    DiseaseSimilarityInput,
    DiseaseTargetsInput,
    GenePhenotypeInput,
    HPOTermInput,
    ICD10ToMONDOInput,
    MONDOLookupInput,
    MONDOSearchInput,
    PhenotypeToStructureInput,
    TargetDiseaseInput,
    VariantTriageInput,
    _am_label,
    _compute_tier,
    _fetch_clinvar,
    _fetch_disease_context,
    _fetch_gnomad,
    _omim_to_mondo,
    _parse_clinvar_class,
    _parse_hgvs_gene,
    _provenance,
    _uniprot_to_ensembl,
    compare_disease_target_overlap,
    get_common_disease_targets,
    get_disease_targets,
    get_gene_phenotype_profile,
    get_target_diseases,
    lookup_disease,
    lookup_phenotype,
    phenotype_to_structures,
    resolve_icd10_to_mondo,
    search_diseases,
    triage_variant_3d,
)

# ---------------------------------------------------------------------------
# Fixtures: helper builders
# ---------------------------------------------------------------------------


def _disease_record(mondo_id: str = "MONDO:0001234", name: str = "Test Disease") -> DiseaseRecord:
    return DiseaseRecord(
        mondo_id=mondo_id,
        name=name,
        synonyms=("alt",),
        definition="A disease.",
        icd10_codes=("Z99",),
    )


def _phenotype_assoc(disease_id: str = "OMIM:600100", name: str = "X") -> PhenotypeAssociation:
    return PhenotypeAssociation(
        hpo_id="HP:0001250",
        hpo_label="Seizure",
        mondo_id="MONDO:0001",
        disease_name=name,
    )


def _disease_by_phenotype(disease_id: str = "OMIM:600100", name: str = "X") -> DiseaseByPhenotype:
    return DiseaseByPhenotype(
        disease_id=disease_id,
        disease_name=name,
        hpo_id="HP:0001250",
        hpo_label="Seizure",
    )


def _evidence_score(
    ensembl_id: str = "ENSG000001", gene: str = "FOO", uniprot: str = "P1"
) -> TargetEvidenceScore:
    return TargetEvidenceScore(
        target_ensembl_id=ensembl_id,
        target_gene_symbol=gene,
        uniprot_id=uniprot,
        disease_mondo_id="MONDO:0001",
        disease_name="X",
        overall_score=0.8,
        drug_count=2,
        tractable=True,
    )


class _AsyncCtx:
    """Async context manager that returns a target object on __aenter__."""

    def __init__(self, target: Any) -> None:
        self._target = target

    async def __aenter__(self) -> Any:
        return self._target

    async def __aexit__(self, *_: object) -> None:
        return None


def _patch_client_class(monkeypatch: pytest.MonkeyPatch, path: str, instance: Any) -> Any:
    """Patch a client class constructor so it returns ``instance`` from ``async with``."""

    def factory(*_a: Any, **_kw: Any) -> Any:
        return _AsyncCtx(instance)

    monkeypatch.setattr(path, factory)
    return instance


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_provenance_includes_sources() -> None:
    p = _provenance(mondo="OLS4", hpo="JAX")
    assert "mondo=OLS4" in p
    assert "hpo=JAX" in p


def test_provenance_skips_empty_sources() -> None:
    p = _provenance(mondo="OLS4", missing="")
    assert "mondo=OLS4" in p
    assert "missing" not in p


def test_parse_hgvs_gene_simple() -> None:
    assert _parse_hgvs_gene("BRCA1:c.181T>G") == ("BRCA1", "c.181T>G")


def test_parse_hgvs_gene_refseq_returns_empty() -> None:
    gene, change = _parse_hgvs_gene("NM_007294.3:c.181T>G")
    assert gene == ""
    assert change == "c.181T>G"


def test_parse_hgvs_gene_lowercase_refseq_is_not_a_gene() -> None:
    assert _parse_hgvs_gene("nm_007294.4:c.181T>G") == ("", "c.181T>G")


def test_parse_hgvs_gene_refseq_NR() -> None:
    gene, change = _parse_hgvs_gene("NR_123:c.X")
    assert gene == ""
    assert change == "c.X"


def test_parse_hgvs_gene_invalid() -> None:
    assert _parse_hgvs_gene("invalid string") == ("", "")


def test_parse_hgvs_gene_refseq_with_gene_parens() -> None:
    # Canonical ClinVar form: gene carried in parentheses after the transcript.
    assert _parse_hgvs_gene("NM_007294.4(BRCA1):c.5266dupC") == ("BRCA1", "c.5266dupC")


def test_parse_hgvs_gene_hyphenated_symbol() -> None:
    assert _parse_hgvs_gene("HLA-A:c.100A>G") == ("HLA-A", "c.100A>G")


def test_parse_hgvs_gene_ensembl_transcript_returns_empty() -> None:
    gene, change = _parse_hgvs_gene("ENST00000357654:c.181T>G")
    assert gene == ""
    assert change == "c.181T>G"


def test_parse_hgvs_gene_genomic_accession_returns_empty() -> None:
    # Genomic RefSeq accessions are not gene symbols.
    assert _parse_hgvs_gene("NC_000017.11:g.43044295G>C") == ("", "g.43044295G>C")


def test_parse_hgvs_gene_chromosome_returns_empty() -> None:
    # Bare chromosome names are not gene symbols.
    assert _parse_hgvs_gene("chr17:g.43094692G>A") == ("", "g.43094692G>A")
    assert _parse_hgvs_gene("chrX:g.100A>G") == ("", "g.100A>G")


@pytest.mark.parametrize(
    ("score", "expected_substring"),
    [
        (None, "Not available"),
        (0.9, "Likely pathogenic"),
        (0.2, "Likely benign"),
        (0.4, "Uncertain"),
    ],
)
def test_am_label_branches(score: float | None, expected_substring: str) -> None:
    assert expected_substring in _am_label(score)


@pytest.mark.parametrize(
    ("cls", "am", "expected"),
    [
        (PathogenicityClass.PATHOGENIC, None, "NOT_ASSESSED"),
        (PathogenicityClass.LIKELY_PATHOGENIC, None, "NOT_ASSESSED"),
        (PathogenicityClass.BENIGN, None, "NOT_ASSESSED"),
        (PathogenicityClass.NOT_PROVIDED, 0.9, "NOT_ASSESSED"),
        (PathogenicityClass.NOT_PROVIDED, 0.1, "NOT_ASSESSED"),
        (PathogenicityClass.UNCERTAIN, None, "NOT_ASSESSED"),
        (PathogenicityClass.NOT_PROVIDED, None, "NOT_ASSESSED"),
        (PathogenicityClass.NOT_PROVIDED, 0.4, "NOT_ASSESSED"),
    ],
)
def test_compute_tier_never_infers_clinical_risk(
    cls: PathogenicityClass, am: float | None, expected: str
) -> None:
    assert _compute_tier(cls, am) == expected


def test_parse_clinvar_class_returns_pathogenicity() -> None:
    assert _parse_clinvar_class("Pathogenic") == PathogenicityClass.PATHOGENIC


# ---------------------------------------------------------------------------
# lookup_disease
# ---------------------------------------------------------------------------


async def test_lookup_disease_with_hierarchy(monkeypatch: pytest.MonkeyPatch) -> None:
    record = _disease_record()
    parents = [MagicMock(id="MONDO:0002", label="Parent")]
    children = [MagicMock(id="MONDO:0003", label="Child")]

    mock_client = MagicMock()
    mock_client.lookup = AsyncMock(return_value=record)
    mock_client.ancestors = AsyncMock(return_value=parents)
    mock_client.children = AsyncMock(return_value=children)
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_client)

    result = await lookup_disease(MONDOLookupInput(mondo_id="MONDO:0001234"))
    parsed = json.loads(result.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert "hierarchy" in parsed
    assert parsed["hierarchy"]["parents"][0]["id"] == "MONDO:0002"


async def test_lookup_disease_no_hierarchy(monkeypatch: pytest.MonkeyPatch) -> None:
    record = _disease_record()
    mock_client = MagicMock()
    mock_client.lookup = AsyncMock(return_value=record)
    mock_client.ancestors = AsyncMock(return_value=[])
    mock_client.children = AsyncMock(return_value=[])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_client)

    result = await lookup_disease(
        MONDOLookupInput(mondo_id="MONDO:0001234", include_hierarchy=False)
    )
    parsed = json.loads(result.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert "hierarchy" not in parsed


async def test_lookup_disease_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_client = MagicMock()
    mock_client.lookup = AsyncMock(side_effect=KeyError("missing"))
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_client)

    result = await lookup_disease(MONDOLookupInput(mondo_id="MONDO:9999"))
    parsed = json.loads(result)
    assert parsed["status"] == "not_found"


async def test_lookup_disease_error(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_client = MagicMock()
    mock_client.lookup = AsyncMock(side_effect=RuntimeError("oops"))
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_client)

    with pytest.raises(ToolError):
        await lookup_disease(MONDOLookupInput(mondo_id="MONDO:9999"))


# ---------------------------------------------------------------------------
# MCP contract: failures set isError, negative results do not (end-to-end)
# ---------------------------------------------------------------------------


async def test_lookup_disease_mcp_contract_iserror(monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end MCP contract check via an in-memory FastMCP Client.

    A genuine upstream failure (RuntimeError) must surface as a real error
    result (``is_error is True``); a not-found negative result (KeyError →
    ``status: not_found``) must remain a successful result
    (``is_error is False``). Mirrors uniprot-mcp #88.
    """
    # 1. Upstream failure → isError True.
    failing = MagicMock()
    failing.lookup = AsyncMock(side_effect=RuntimeError("upstream boom"))
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", failing)

    async with Client(mcp) as client:
        error_result = await client.call_tool(
            "lookup_disease",
            {"params": {"mondo_id": "MONDO:9999"}},
            raise_on_error=False,
        )
        assert error_result.is_error is True

    # 2. Not-found negative result → isError False (guard clause preserved).
    not_found = MagicMock()
    not_found.lookup = AsyncMock(side_effect=KeyError("missing"))
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", not_found)

    async with Client(mcp) as client:
        ok_result = await client.call_tool(
            "lookup_disease",
            {"params": {"mondo_id": "MONDO:9999"}},
            raise_on_error=False,
        )
        assert ok_result.is_error is False


# ---------------------------------------------------------------------------
# search_diseases
# ---------------------------------------------------------------------------


async def test_search_diseases_success(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_result = MagicMock()
    mock_result.to_dict.return_value = {"mondo_id": "MONDO:0001"}
    mock_client = MagicMock()
    mock_client.search = AsyncMock(return_value=[mock_result])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_client)

    out = await search_diseases(MONDOSearchInput(query="cancer"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert parsed["count"] == 1


async def test_search_diseases_no_results(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_client = MagicMock()
    mock_client.search = AsyncMock(return_value=[])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_client)

    out = await search_diseases(MONDOSearchInput(query="not found"))
    parsed = json.loads(out)
    assert parsed["status"] == "no_results"


async def test_search_diseases_error(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_client = MagicMock()
    mock_client.search = AsyncMock(side_effect=RuntimeError("boom"))
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_client)

    with pytest.raises(ToolError):
        await search_diseases(MONDOSearchInput(query="xy"))


# ---------------------------------------------------------------------------
# lookup_phenotype
# ---------------------------------------------------------------------------


async def test_lookup_phenotype_with_diseases(monkeypatch: pytest.MonkeyPatch) -> None:
    term = MagicMock()
    term.to_dict.return_value = {"id": "HP:0001250"}
    disease = _phenotype_assoc()
    parents = [MagicMock(id="HP:0001", label="parent")]

    mock_client = MagicMock()
    mock_client.lookup = AsyncMock(return_value=term)
    mock_client.diseases_for_phenotype = AsyncMock(return_value=[disease])
    mock_client.ancestors = AsyncMock(return_value=parents)
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", mock_client)

    out = await lookup_phenotype(HPOTermInput(hpo_id="HP:0001250"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert "associated_diseases" in parsed


async def test_lookup_phenotype_no_diseases(monkeypatch: pytest.MonkeyPatch) -> None:
    term = MagicMock()
    term.to_dict.return_value = {"id": "HP:0001"}
    mock_client = MagicMock()
    mock_client.lookup = AsyncMock(return_value=term)
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", mock_client)

    out = await lookup_phenotype(HPOTermInput(hpo_id="HP:0001", include_diseases=False))
    parsed = json.loads(out.split("---")[0].strip())
    assert "associated_diseases" not in parsed


async def test_lookup_phenotype_error(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_client = MagicMock()
    mock_client.lookup = AsyncMock(side_effect=RuntimeError("err"))
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", mock_client)

    with pytest.raises(ToolError):
        await lookup_phenotype(HPOTermInput(hpo_id="HP:0001"))


# ---------------------------------------------------------------------------
# get_gene_phenotype_profile
# ---------------------------------------------------------------------------


def _ensembl_mock(ncbi_gene_id: str) -> MagicMock:
    client = MagicMock()
    client.ncbi_gene_id = AsyncMock(return_value=ncbi_gene_id)
    return client


async def test_gene_phenotype_profile_full(monkeypatch: pytest.MonkeyPatch) -> None:
    pheno = MagicMock()
    pheno.to_dict.return_value = {"hpo_id": "HP:0001"}

    hpo_client = MagicMock()
    hpo_client.phenotypes_for_gene_id = AsyncMock(return_value=[pheno])

    gnomad_client = MagicMock()
    gnomad_client.gene_constraint = AsyncMock(return_value={"loeuf": 0.3})

    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.EnsemblClient", _ensembl_mock("672")
    )
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.GnomADClient", gnomad_client
    )

    out = await get_gene_phenotype_profile(GenePhenotypeInput(gene_symbol="BRCA1"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert parsed["phenotype_count"] == 1
    assert parsed["gnomad_constraint"] == {"loeuf": 0.3}
    hpo_client.phenotypes_for_gene_id.assert_awaited_once_with("NCBIGene:672", gene_symbol="BRCA1")


async def test_gene_phenotype_profile_no_constraint(monkeypatch: pytest.MonkeyPatch) -> None:
    hpo_client = MagicMock()
    hpo_client.phenotypes_for_gene_id = AsyncMock(return_value=[])
    gnomad_client = MagicMock()
    gnomad_client.gene_constraint = AsyncMock(return_value={})
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.EnsemblClient", _ensembl_mock("672")
    )
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.GnomADClient", gnomad_client
    )

    out = await get_gene_phenotype_profile(
        GenePhenotypeInput(gene_symbol="X", include_constraint=False)
    )
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert parsed["gnomad_constraint"] == {}


async def test_gene_phenotype_profile_no_entrez(monkeypatch: pytest.MonkeyPatch) -> None:
    """No Entrez mapping ⇒ skip the HPO call, still report gnomAD constraint."""
    hpo_client = MagicMock()
    hpo_client.phenotypes_for_gene_id = AsyncMock(return_value=[MagicMock()])
    gnomad_client = MagicMock()
    gnomad_client.gene_constraint = AsyncMock(return_value={"loeuf": 0.5})
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.EnsemblClient", _ensembl_mock("")
    )
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.GnomADClient", gnomad_client
    )

    out = await get_gene_phenotype_profile(GenePhenotypeInput(gene_symbol="OBSCURE"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert parsed["phenotype_count"] == 0
    assert parsed["gnomad_constraint"] == {"loeuf": 0.5}
    hpo_client.phenotypes_for_gene_id.assert_not_called()


async def test_gene_phenotype_profile_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    hpo_client = MagicMock()
    hpo_client.phenotypes_for_gene_id = AsyncMock(side_effect=RuntimeError("err1"))
    gnomad_client = MagicMock()
    gnomad_client.gene_constraint = AsyncMock(side_effect=RuntimeError("err2"))
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.EnsemblClient", _ensembl_mock("672")
    )
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.GnomADClient", gnomad_client
    )

    out = await get_gene_phenotype_profile(GenePhenotypeInput(gene_symbol="X"))
    parsed = json.loads(out.split("---")[0].strip())
    # Both raised, returned empty lists/dicts
    assert parsed["phenotype_count"] == 0
    # ... and the result says that nothing was retrieved, instead of "success".
    assert parsed["status"] == "error"
    assert parsed["phenotypes"] == []
    assert parsed["gnomad_constraint"] == {}
    assert parsed["data_sources_status"] == {"hpo": "failed", "gnomad": "failed"}
    assert parsed["lookup_summary"] == {
        "attempted": ["hpo", "gnomad"],
        "answered": [],
        "failed": ["hpo", "gnomad"],
        "skipped": [],
        "failure_reasons": {"hpo": "RuntimeError: err1", "gnomad": "RuntimeError: err2"},
    }
    assert "retrieval failure, not evidence" in parsed["error"]
    assert "message" not in parsed


def _gene_profile_clients(
    monkeypatch: pytest.MonkeyPatch, *, ncbi_gene_id: str, phenotypes: Any, constraint: Any
) -> tuple[MagicMock, MagicMock]:
    """Patch the three clients; an exception instance is raised by its lookup."""

    def lookup(value: Any) -> AsyncMock:
        if isinstance(value, BaseException):
            return AsyncMock(side_effect=value)
        return AsyncMock(return_value=value)

    hpo_client = MagicMock()
    hpo_client.phenotypes_for_gene_id = lookup(phenotypes)
    gnomad_client = MagicMock()
    gnomad_client.gene_constraint = lookup(constraint)
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.EnsemblClient", _ensembl_mock(ncbi_gene_id)
    )
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.GnomADClient", gnomad_client
    )
    return hpo_client, gnomad_client


def _phenotype(hpo_id: str = "HP:0001250") -> MagicMock:
    phenotype = MagicMock()
    phenotype.to_dict.return_value = {"hpo_id": hpo_id}
    return phenotype


def _split(out: str) -> tuple[dict[str, Any], str]:
    """Return the JSON payload of a tool result and its provenance footer."""
    body, _, footer = out.partition("\n\n---\n")
    return json.loads(body), footer


async def test_gene_phenotype_profile_reports_the_sources_it_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gene_profile_clients(
        monkeypatch,
        ncbi_gene_id="672",
        phenotypes=[_phenotype()],
        constraint={"constraint_available": True, "loeuf": 0.3},
    )
    parsed, footer = _split(
        await get_gene_phenotype_profile(GenePhenotypeInput(gene_symbol="BRCA1"))
    )
    assert parsed["status"] == "success"
    assert parsed["data_sources_status"] == {"hpo": "ok", "gnomad": "ok"}
    assert parsed["lookup_summary"] == {
        "attempted": ["hpo", "gnomad"],
        "answered": ["hpo", "gnomad"],
        "failed": [],
        "skipped": [],
        "failure_reasons": {},
    }
    assert "error" not in parsed
    assert "message" not in parsed
    assert "ensembl=current | hpo=JAX-HPO | gnomad=gnomAD-r4" in footer


async def test_gene_phenotype_profile_failed_hpo_is_not_an_empty_phenotype_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The defect this guards: a failed HPO request used to read as "no phenotypes"."""
    _gene_profile_clients(
        monkeypatch,
        ncbi_gene_id="672",
        phenotypes=RuntimeError("HPO 503"),
        constraint={"constraint_available": True, "loeuf": 0.3},
    )
    parsed, _ = _split(await get_gene_phenotype_profile(GenePhenotypeInput(gene_symbol="BRCA1")))
    assert parsed["status"] == "partial"
    assert (parsed["phenotype_count"], parsed["phenotypes"]) == (0, [])
    assert parsed["gnomad_constraint"]["loeuf"] == 0.3
    assert parsed["data_sources_status"] == {"hpo": "failed", "gnomad": "ok"}
    assert parsed["lookup_summary"]["answered"] == ["gnomad"]
    assert parsed["lookup_summary"]["failure_reasons"] == {"hpo": "RuntimeError: HPO 503"}
    assert "error" not in parsed


async def test_gene_phenotype_profile_failed_gnomad_is_not_missing_constraint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gene_profile_clients(
        monkeypatch,
        ncbi_gene_id="672",
        phenotypes=[_phenotype()],
        constraint=RuntimeError("gnomAD timeout"),
    )
    parsed, _ = _split(await get_gene_phenotype_profile(GenePhenotypeInput(gene_symbol="BRCA1")))
    assert parsed["status"] == "partial"
    assert parsed["phenotype_count"] == 1
    assert parsed["gnomad_constraint"] == {}
    assert parsed["data_sources_status"] == {"hpo": "ok", "gnomad": "failed"}
    assert parsed["lookup_summary"]["failure_reasons"] == {"gnomad": "RuntimeError: gnomAD timeout"}


async def test_gene_phenotype_profile_empty_answers_are_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unavailable = {"gene_symbol": "X", "constraint_available": False}
    _gene_profile_clients(monkeypatch, ncbi_gene_id="672", phenotypes=[], constraint=unavailable)
    parsed, _ = _split(await get_gene_phenotype_profile(GenePhenotypeInput(gene_symbol="X")))
    assert parsed["status"] == "success"
    assert parsed["data_sources_status"] == {"hpo": "no_data", "gnomad": "no_data"}
    assert parsed["lookup_summary"]["answered"] == ["hpo", "gnomad"]
    assert parsed["gnomad_constraint"] == unavailable  # passed on as the source gave it


async def test_gene_phenotype_profile_unexpected_gnomad_response_is_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gene_profile_clients(
        monkeypatch, ncbi_gene_id="672", phenotypes=[_phenotype()], constraint=["not", "a", "dict"]
    )
    parsed, _ = _split(await get_gene_phenotype_profile(GenePhenotypeInput(gene_symbol="X")))
    assert parsed["status"] == "partial"
    assert parsed["gnomad_constraint"] == {}
    assert parsed["data_sources_status"]["gnomad"] == "invalid_response"
    assert parsed["lookup_summary"]["failure_reasons"] == {
        "gnomad": "unexpected response of type list"
    }


async def test_gene_phenotype_profile_unresolved_gene_says_hpo_was_not_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hpo_client, _ = _gene_profile_clients(
        monkeypatch,
        ncbi_gene_id="",
        phenotypes=[_phenotype()],
        constraint={"constraint_available": True, "loeuf": 0.5},
    )
    parsed, footer = _split(
        await get_gene_phenotype_profile(GenePhenotypeInput(gene_symbol="OBSCURE"))
    )
    hpo_client.phenotypes_for_gene_id.assert_not_called()
    assert parsed["status"] == "success"
    assert parsed["data_sources_status"] == {"hpo": "skipped_gene_not_resolved", "gnomad": "ok"}
    assert parsed["lookup_summary"]["skipped"] == ["hpo"]
    assert parsed["lookup_summary"]["attempted"] == ["gnomad"]
    assert "not evidence that the gene has no phenotype associations" in parsed["message"]
    assert "OBSCURE" in parsed["message"]
    # HPO was not queried, so the footer does not name it.
    assert "hpo=" not in footer
    assert "ensembl=current | gnomad=gnomAD-r4" in footer


async def test_gene_phenotype_profile_nothing_attempted_names_only_ensembl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, gnomad_client = _gene_profile_clients(
        monkeypatch, ncbi_gene_id="", phenotypes=[], constraint={}
    )
    parsed, footer = _split(
        await get_gene_phenotype_profile(
            GenePhenotypeInput(gene_symbol="OBSCURE", include_constraint=False)
        )
    )
    gnomad_client.gene_constraint.assert_not_called()
    assert parsed["status"] == "success"
    assert parsed["data_sources_status"] == {
        "hpo": "skipped_gene_not_resolved",
        "gnomad": "skipped",
    }
    assert parsed["lookup_summary"]["attempted"] == []
    assert "message" in parsed
    assert "error" not in parsed
    assert footer.rstrip("*").endswith("ensembl=current")


async def test_gene_phenotype_profile_outer_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raise on context manager construction → outer exception path."""

    class _Boom:
        async def __aenter__(self) -> Any:
            raise RuntimeError("ctx fail")

        async def __aexit__(self, *_: object) -> None:
            return None

    monkeypatch.setattr("alphafold_sovereign.tools.disease.EnsemblClient", lambda *a, **kw: _Boom())
    monkeypatch.setattr("alphafold_sovereign.tools.disease.HPOClient", lambda *a, **kw: _Boom())
    with pytest.raises(ToolError):
        await get_gene_phenotype_profile(GenePhenotypeInput(gene_symbol="X"))


# ---------------------------------------------------------------------------
# get_disease_targets
# ---------------------------------------------------------------------------


async def test_get_disease_targets_success(monkeypatch: pytest.MonkeyPatch) -> None:
    target = _evidence_score()
    untractable = TargetEvidenceScore(
        target_ensembl_id="ENSG2",
        target_gene_symbol="BAR",
        uniprot_id="P2",
        disease_mondo_id="X",
        disease_name="Y",
        overall_score=0.01,  # below default min_score
        tractable=False,
    )
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(return_value=[target, untractable])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await get_disease_targets(DiseaseTargetsInput(disease_id="MONDO:0001"))
    parsed = json.loads(out.split("---")[0].strip())
    # min_score filtered the second
    assert parsed["total_returned"] == 1


async def test_get_disease_targets_tractable_only(monkeypatch: pytest.MonkeyPatch) -> None:
    nontract = TargetEvidenceScore(
        target_ensembl_id="E1",
        target_gene_symbol="G",
        uniprot_id="P",
        disease_mondo_id="X",
        disease_name="Y",
        overall_score=0.9,
        tractable=False,
    )
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(return_value=[nontract])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await get_disease_targets(
        DiseaseTargetsInput(disease_id="MONDO:0001", include_tractable_only=True)
    )
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["total_returned"] == 0


async def test_get_disease_targets_error(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(side_effect=RuntimeError("ot fail"))
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    with pytest.raises(ToolError):
        await get_disease_targets(DiseaseTargetsInput(disease_id="MONDO:0001"))


async def test_get_disease_targets_reports_an_unknown_disease_as_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(
        side_effect=DiseaseNotFoundError("Open Targets has no disease MONDO_9999999")
    )
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    parsed = json.loads(await get_disease_targets(DiseaseTargetsInput(disease_id="MONDO:9999999")))

    assert parsed["status"] == "not_found"
    assert parsed["disease_id"] == "MONDO:9999999"
    assert "not evidence that the disease has no associated targets" in parsed["message"]
    assert "total_returned" not in parsed
    assert mock_client.associated_targets.await_args.kwargs["require_known"] is True


# ---------------------------------------------------------------------------
# get_target_diseases
# ---------------------------------------------------------------------------


async def test_get_target_diseases_with_explicit_ensembl(monkeypatch: pytest.MonkeyPatch) -> None:
    score = MagicMock()
    score.to_dict.return_value = {"disease": "X"}
    mock_client = MagicMock()
    mock_client.associated_diseases = AsyncMock(return_value=[score])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await get_target_diseases(TargetDiseaseInput(uniprot_id="P38398", ensembl_id="ENSG0001"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["ensembl_id"] == "ENSG0001"
    assert parsed["total_returned"] == 1


async def test_get_target_diseases_via_uniprot_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_resolve(uniprot_id: str) -> str:
        return "ENSG_lookup"

    monkeypatch.setattr("alphafold_sovereign.tools.disease._uniprot_to_ensembl", fake_resolve)

    score = MagicMock()
    score.to_dict.return_value = {"x": 1}
    mock_client = MagicMock()
    mock_client.associated_diseases = AsyncMock(return_value=[score])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await get_target_diseases(TargetDiseaseInput(uniprot_id="P38398"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["ensembl_id"] == "ENSG_lookup"


async def test_get_target_diseases_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "alphafold_sovereign.tools.disease._uniprot_to_ensembl",
        AsyncMock(return_value="ENSG_lookup"),
    )
    mock_client = MagicMock()
    mock_client.associated_diseases = AsyncMock(side_effect=RuntimeError("bad"))
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    with pytest.raises(ToolError):
        await get_target_diseases(TargetDiseaseInput(uniprot_id="P38398"))


# ---------------------------------------------------------------------------
# get_common_disease_targets
# ---------------------------------------------------------------------------


async def test_get_common_disease_targets_invalid_category() -> None:
    out = await get_common_disease_targets(CommonDiseaseInput(category="not_a_real_category"))
    parsed = json.loads(out)
    assert parsed["status"] == "error"


async def test_get_common_disease_targets_invalid_disease_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = await get_common_disease_targets(
        CommonDiseaseInput(category="oncology", disease_name="not_present_disease")
    )
    parsed = json.loads(out)
    assert parsed["status"] == "error"


async def test_get_common_disease_targets_no_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    """When no disease_name is set, all diseases in the category are profiled."""
    target = _evidence_score()
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(return_value=[target])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await get_common_disease_targets(CommonDiseaseInput(category="rare"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert parsed["diseases_profiled"] >= 1
    # Every lookup answered: the counts say so and no error is reported.
    assert parsed["diseases_requested"] == parsed["diseases_profiled"] == len(parsed["profile"])
    assert parsed["diseases_failed"] == 0
    assert "error" not in parsed
    assert all("top_targets" in entry for entry in parsed["profile"].values())


async def test_get_common_disease_targets_filtered_disease(monkeypatch: pytest.MonkeyPatch) -> None:
    """Filter to a specific disease within the category."""
    target = _evidence_score()
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(return_value=[target])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await get_common_disease_targets(
        CommonDiseaseInput(category="oncology", disease_name="breast carcinoma")
    )
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert "breast_carcinoma" in parsed["profile"]


async def test_get_common_disease_targets_with_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    """A lookup that raises is captured per disease, and is not reported as success.

    Release 1.5.12 returned ``status: "success"`` and ``diseases_profiled: 1``
    here, with the only lookup failed.
    """
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(side_effect=RuntimeError("ot fail"))
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await get_common_disease_targets(
        CommonDiseaseInput(category="rare", disease_name="phenylketonuria")
    )
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "error"
    assert parsed["category"] == "rare"
    assert (parsed["diseases_requested"], parsed["diseases_profiled"]) == (1, 0)
    assert parsed["diseases_failed"] == 1
    assert parsed["error"].startswith("All 1 Open Targets lookups failed")
    assert "not evidence that these diseases have no associated targets" in parsed["error"]
    # The per-disease reason is kept, with the identifier that was asked for.
    assert parsed["profile"] == {
        "phenylketonuria": {"error": "ot fail", "mondo_id": "MONDO:0009861"}
    }


async def test_get_common_disease_targets_all_lookups_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every lookup of a category fails: the answer is an error, not an empty success."""
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(side_effect=RuntimeError("upstream down"))
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await get_common_disease_targets(CommonDiseaseInput(category="rare"))
    parsed = json.loads(out.split("---")[0].strip())
    requested = len(COMMON_DISEASE_ROOTS["rare"])
    assert parsed["status"] == "error"
    assert parsed["diseases_requested"] == parsed["diseases_failed"] == requested
    assert parsed["diseases_profiled"] == 0
    assert parsed["error"].startswith(f"All {requested} Open Targets lookups failed")
    assert set(parsed["profile"]) == set(COMMON_DISEASE_ROOTS["rare"])
    assert all(entry["error"] == "upstream down" for entry in parsed["profile"].values())
    assert not any("top_targets" in entry for entry in parsed["profile"].values())


async def test_get_common_disease_targets_some_lookups_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Some lookups fail: the status is partial and the counts name both sides."""
    failing = COMMON_DISEASE_ROOTS["rare"]["cystic_fibrosis"]

    async def associated_targets(mondo_id: str, *, limit: int) -> list[TargetEvidenceScore]:
        if mondo_id == failing:
            raise RuntimeError("timed out")
        return [_evidence_score()]

    mock_client = MagicMock()
    mock_client.associated_targets = associated_targets
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await get_common_disease_targets(CommonDiseaseInput(category="rare"))
    parsed = json.loads(out.split("---")[0].strip())
    requested = len(COMMON_DISEASE_ROOTS["rare"])
    assert parsed["status"] == "partial"
    assert parsed["diseases_requested"] == requested
    assert parsed["diseases_profiled"] == requested - 1
    assert parsed["diseases_failed"] == 1
    # A partial answer carries no top-level error; the failed entry says why.
    assert "error" not in parsed
    assert parsed["profile"]["cystic_fibrosis"] == {"error": "timed out", "mondo_id": failing}
    answered = {name: e for name, e in parsed["profile"].items() if name != "cystic_fibrosis"}
    assert len(answered) == requested - 1
    assert all(len(entry["top_targets"]) == 1 for entry in answered.values())


# ---------------------------------------------------------------------------
# triage_variant_3d
# ---------------------------------------------------------------------------


async def test_triage_variant_3d_invalid_hgvs() -> None:
    out = await triage_variant_3d(VariantTriageInput(hgvs="garbage"))
    parsed = json.loads(out)
    assert parsed["status"] == "error"


async def test_triage_variant_3d_full(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_clinvar(hgvs: str, gene: str) -> dict[str, Any]:
        return {
            "classification": "Pathogenic",
            "review_status": "criteria provided",
            "variation_id": "12345",
            "conditions": ["Breast cancer"],
        }

    async def fake_gnomad(hgvs: str, gene: str) -> dict[str, Any]:
        return {"alphamissense_score": 0.9, "global_af": 1e-5}

    async def fake_disease(gene: str) -> dict[str, Any]:
        return {"note": "context"}

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", fake_clinvar)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_gnomad", fake_gnomad)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_disease_context", fake_disease)

    out = await triage_variant_3d(VariantTriageInput(hgvs="BRCA1:c.181T>G"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert parsed["pathogenicity_tier"] == "NOT_ASSESSED"
    assert "structure_note" in parsed


async def test_triage_variant_3d_without_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_clinvar(hgvs: str, gene: str) -> dict[str, Any]:
        return {}

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", fake_clinvar)

    out = await triage_variant_3d(
        VariantTriageInput(
            hgvs="TP53:c.817C>T",
            include_gnomad=False,
            include_disease_context=False,
            include_structure=False,
        )
    )
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert "structure_note" not in parsed


async def test_triage_variant_3d_disease_only_no_gnomad(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: with gnomAD off but disease context on, the disease
    result must land in disease_context (not population_genetics).

    The old positional unpacking assigned fetched[1] (the disease result,
    since coros == [clinvar, disease]) to gnomad_data, leaking it into
    population_genetics AND disease_context.
    """
    sentinel = {"note": "DISEASE_SENTINEL", "stub": True}

    async def fake_clinvar(hgvs: str, gene: str) -> dict[str, Any]:
        return {"classification": "Pathogenic"}

    async def fake_disease(gene: str) -> dict[str, Any]:
        return sentinel

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", fake_clinvar)
    # Deliberately do NOT patch _fetch_gnomad: it must not be called.
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_disease_context", fake_disease)

    out = await triage_variant_3d(
        VariantTriageInput(
            hgvs="BRCA1:c.181T>G",
            include_gnomad=False,
            include_disease_context=True,
            include_structure=False,
        )
    )
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    # gnomAD was off → population_genetics empty (the bug leaked the disease here)
    assert parsed["population_genetics"] == {}
    # disease context correctly carries the sentinel
    assert parsed["disease_context"] == sentinel
    assert "gnomAD" not in parsed["sources_queried"]


_TRIAGE_DEFAULT_PATHOGENICITY = {
    "alphamissense_score": None,
    "alphamissense_interpretation": "Not available",
    "clinvar_classification": "Not provided",
    "clinvar_review_status": "",
    "clinvar_variation_id": "",
    "clinvar_conditions": [],
}


async def test_triage_variant_3d_reports_error_when_every_lookup_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Release 1.5.12 answered ``status: success`` when both lookups raised."""

    async def fake_clinvar(hgvs: str, gene: str) -> dict[str, Any]:
        raise RuntimeError("cv fail")

    async def fake_gnomad(hgvs: str, gene: str) -> dict[str, Any]:
        raise RuntimeError("gn fail")

    async def fake_disease(gene: str) -> dict[str, Any]:
        raise RuntimeError("dis fail")

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", fake_clinvar)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_gnomad", fake_gnomad)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_disease_context", fake_disease)

    out = await triage_variant_3d(VariantTriageInput(hgvs="BRCA1:c.1T>G"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "error"
    assert parsed["error"] == (
        "Every attempted evidence lookup failed (clinvar, gnomad), so no source evidence "
        "was retrieved. This is a retrieval failure, not evidence about the variant: the "
        "pathogenicity and population fields hold their defaults. "
        "lookup_summary.failure_reasons gives each reason."
    )
    assert parsed["data_sources_status"] == {"clinvar": "failed", "gnomad": "failed"}
    assert parsed["lookup_summary"] == {
        "attempted": ["clinvar", "gnomad"],
        "answered": [],
        "failed": ["clinvar", "gnomad"],
        "skipped": [],
        "failure_reasons": {
            "clinvar": "RuntimeError: cv fail",
            "gnomad": "RuntimeError: gn fail",
        },
    }
    # The report keeps every field it had; the clinical section is untouched.
    assert parsed["hgvs"] == "BRCA1:c.1T>G"
    assert parsed["gene_symbol"] == "BRCA1"
    assert parsed["pathogenicity_tier"] == "NOT_ASSESSED"
    assert parsed["pathogenicity"] == _TRIAGE_DEFAULT_PATHOGENICITY
    assert parsed["population_genetics"] == {}
    assert parsed["clinvar_unverified_candidate"] is None
    assert parsed["disease_context"] == {}
    assert parsed["sources_queried"] == ["ClinVar", "gnomAD"]
    assert "structure_note" in parsed


_CANDIDATE_ONLY = {
    "clinvar_unverified_candidate": {
        "variation_id": "900001",
        "name": "NM_007294.4(BRCA1):c.181T>G",
        "identity_status": "candidate_text_not_allele_verified",
    }
}


@pytest.mark.parametrize(
    ("clinvar_result", "gnomad_result", "expected", "status", "reasons"),
    [
        ({}, {}, ("no_data", "no_data"), "success", {}),
        ({"classification": "Benign"}, {"loeuf": 0.5}, ("ok", "ok"), "success", {}),
        (
            {"classification": "Benign"},
            {"constraint_available": False},
            ("ok", "no_data"),
            "success",
            {},
        ),
        (_CANDIDATE_ONLY, {"loeuf": 0.5}, ("candidate_only", "ok"), "success", {}),
        (
            RuntimeError("ClinVar unavailable"),
            {"loeuf": 0.5},
            ("failed", "ok"),
            "partial",
            {"clinvar": "RuntimeError: ClinVar unavailable"},
        ),
        (
            {"classification": "Benign"},
            RuntimeError("gnomAD timeout"),
            ("ok", "failed"),
            "partial",
            {"gnomad": "RuntimeError: gnomAD timeout"},
        ),
        (
            {"classification": "Benign"},
            ["malformed"],
            ("ok", "invalid_response"),
            "partial",
            {"gnomad": "expected a JSON object, received list"},
        ),
        (
            {},
            RuntimeError("gnomAD timeout"),
            ("no_data", "failed"),
            "partial",
            {"gnomad": "RuntimeError: gnomAD timeout"},
        ),
        (
            _CANDIDATE_ONLY,
            RuntimeError("gnomAD timeout"),
            ("candidate_only", "failed"),
            "partial",
            {"gnomad": "RuntimeError: gnomAD timeout"},
        ),
        (
            "malformed",
            {"constraint_available": False},
            ("invalid_response", "no_data"),
            "partial",
            {"clinvar": "expected a JSON object, received str"},
        ),
        (
            RuntimeError("ClinVar unavailable"),
            ["malformed"],
            ("failed", "invalid_response"),
            "error",
            {
                "clinvar": "RuntimeError: ClinVar unavailable",
                "gnomad": "expected a JSON object, received list",
            },
        ),
        (
            None,
            TimeoutError("gnomAD timeout"),
            ("invalid_response", "failed"),
            "error",
            {
                "clinvar": "expected a JSON object, received NoneType",
                "gnomad": "TimeoutError: gnomAD timeout",
            },
        ),
    ],
    ids=[
        "no_data+no_data",
        "ok+ok",
        "ok+no_data",
        "candidate_only+ok",
        "failed+ok",
        "ok+failed",
        "ok+invalid_response",
        "no_data+failed",
        "candidate_only+failed",
        "invalid_response+no_data",
        "failed+invalid_response",
        "invalid_response+failed",
    ],
)
async def test_triage_variant_3d_source_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    clinvar_result: Any,
    gnomad_result: Any,
    expected: tuple[str, str],
    status: str,
    reasons: dict[str, str],
) -> None:
    """``status`` follows the two lookups; each row states what it should be."""

    async def fake_clinvar(hgvs: str, gene: str) -> Any:
        if isinstance(clinvar_result, BaseException):
            raise clinvar_result
        return clinvar_result

    async def fake_gnomad(hgvs: str, gene: str) -> Any:
        if isinstance(gnomad_result, BaseException):
            raise gnomad_result
        return gnomad_result

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", fake_clinvar)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_gnomad", fake_gnomad)

    out = await triage_variant_3d(
        VariantTriageInput(
            hgvs="BRCA1:c.181T>G",
            include_gnomad=True,
            include_disease_context=False,
            include_structure=False,
        )
    )
    parsed = json.loads(out.split("---")[0].strip())
    source_status = dict(zip(("clinvar", "gnomad"), expected))
    assert parsed["status"] == status
    assert parsed["data_sources_status"] == source_status
    failed = list(reasons)
    assert parsed["lookup_summary"] == {
        "attempted": ["clinvar", "gnomad"],
        "answered": [source for source in source_status if source not in failed],
        "failed": failed,
        "skipped": [],
        "failure_reasons": reasons,
    }
    assert ("error" in parsed) is (status == "error")


async def test_triage_variant_3d_skips_optional_gnomad(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_clinvar(hgvs: str, gene: str) -> dict[str, Any]:
        return {}

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", fake_clinvar)
    out = await triage_variant_3d(VariantTriageInput(hgvs="BRCA1:c.181T>G", include_gnomad=False))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert parsed["data_sources_status"] == {"clinvar": "no_data", "gnomad": "skipped"}
    assert parsed["lookup_summary"] == {
        "attempted": ["clinvar"],
        "answered": ["clinvar"],
        "failed": [],
        "skipped": ["gnomad"],
        "failure_reasons": {},
    }
    assert "error" not in parsed


async def test_triage_variant_3d_skipped_source_does_not_soften_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClinVar is the only lookup attempted and it fails: nothing was retrieved."""

    async def fake_clinvar(hgvs: str, gene: str) -> dict[str, Any]:
        raise RuntimeError("ClinVar unavailable")

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", fake_clinvar)
    out = await triage_variant_3d(VariantTriageInput(hgvs="BRCA1:c.181T>G", include_gnomad=False))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "error"
    assert parsed["error"].startswith("Every attempted evidence lookup failed (clinvar), ")
    assert parsed["data_sources_status"] == {"clinvar": "failed", "gnomad": "skipped"}
    assert parsed["lookup_summary"] == {
        "attempted": ["clinvar"],
        "answered": [],
        "failed": ["clinvar"],
        "skipped": ["gnomad"],
        "failure_reasons": {"clinvar": "RuntimeError: ClinVar unavailable"},
    }
    assert parsed["sources_queried"] == ["ClinVar"]


async def test_triage_variant_3d_failed_lookup_leaves_the_clinvar_evidence_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gnomAD failure changes the status and the summary, nothing clinical."""
    record = {
        "variation_id": "17661",
        "gene_symbol": "BRCA1",
        "classification": "Pathogenic",
        "review_status": "reviewed by expert panel",
        "conditions": ["Hereditary breast ovarian cancer syndrome"],
        "exact_change_match": True,
    }
    gnomad: dict[str, Any] = {"outcome": {"gene_symbol": "BRCA1", "loeuf": 0.93}}

    async def fake_clinvar(hgvs: str, gene: str) -> dict[str, Any]:
        return dict(record)

    async def fake_gnomad(hgvs: str, gene: str) -> dict[str, Any]:
        if isinstance(gnomad["outcome"], Exception):
            raise gnomad["outcome"]
        return gnomad["outcome"]

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", fake_clinvar)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_gnomad", fake_gnomad)

    async def report() -> dict[str, Any]:
        out = await triage_variant_3d(
            VariantTriageInput(hgvs="NM_007294.4(BRCA1):c.181T>G", include_structure=False)
        )
        return json.loads(out.split("\n\n---", 1)[0])

    answered = await report()
    gnomad["outcome"] = RuntimeError("gnomAD timeout")
    degraded = await report()

    assert answered["status"] == "success"
    assert degraded["status"] == "partial"
    assert "error" not in degraded
    assert degraded["lookup_summary"] == {
        "attempted": ["clinvar", "gnomad"],
        "answered": ["clinvar"],
        "failed": ["gnomad"],
        "skipped": [],
        "failure_reasons": {"gnomad": "RuntimeError: gnomAD timeout"},
    }
    assert degraded["population_genetics"] == {}
    clinical = (
        "pathogenicity_tier",
        "pathogenicity_tier_explanation",
        "pathogenicity",
        "clinvar_unverified_candidate",
    )
    assert {key: degraded[key] for key in clinical} == {key: answered[key] for key in clinical}
    assert degraded["pathogenicity"]["clinvar_classification"] == "Pathogenic"
    changed = {key for key in answered if answered[key] != degraded.get(key)}
    assert changed == {"status", "population_genetics", "data_sources_status", "lookup_summary"}
    assert set(degraded) == set(answered)


async def test_triage_variant_3d_offline_reports_the_refused_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real clients run with the air gap on, through the MCP protocol.

    Release 1.5.12 answered ``status: success`` here although neither source
    was reached.
    """
    monkeypatch.setattr(_base, "_OFFLINE_MODE", True)
    async with Client(mcp) as client:
        result = await client.call_tool(
            "triage_variant_3d", {"params": {"hgvs": "BRCA1:c.181T>G"}}, raise_on_error=False
        )

    assert result.is_error is False
    report = json.loads(result.content[0].text.split("\n\n---", 1)[0])
    assert report["status"] == "error"
    assert report["data_sources_status"] == {"clinvar": "failed", "gnomad": "failed"}
    assert report["lookup_summary"]["failed"] == ["clinvar", "gnomad"]
    assert report["lookup_summary"]["failure_reasons"] == {
        "clinvar": (
            "AirGapError: Air-gap mode active: outbound request to "
            "'eutils.ncbi.nlm.nih.gov' blocked. "
            "Set ALPHAFOLD_OFFLINE=0 or add to ALPHAFOLD_ALLOW_HOSTS."
        ),
        "gnomad": (
            "AirGapError: Air-gap mode active: outbound request to "
            "'gnomad.broadinstitute.org' blocked. "
            "Set ALPHAFOLD_OFFLINE=0 or add to ALPHAFOLD_ALLOW_HOSTS."
        ),
    }
    assert report["pathogenicity_tier"] == "NOT_ASSESSED"
    assert report["pathogenicity"] == _TRIAGE_DEFAULT_PATHOGENICITY


async def test_triage_variant_3d_outer_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    # Make _parse_hgvs_gene raise to force the outer except path
    def bad_parse(hgvs: str) -> tuple[str, str]:
        raise RuntimeError("parse fail")

    monkeypatch.setattr("alphafold_sovereign.tools.disease._parse_hgvs_gene", bad_parse)
    with pytest.raises(ToolError):
        await triage_variant_3d(VariantTriageInput(hgvs="BRCA1:c.1T>G"))


# ---------------------------------------------------------------------------
# phenotype_to_structures
# ---------------------------------------------------------------------------


async def test_phenotype_to_structures_success(monkeypatch: pytest.MonkeyPatch) -> None:
    disease = _disease_by_phenotype(disease_id="OMIM:1", name="D1")
    target = _evidence_score(uniprot="P9")

    hpo_client = MagicMock()
    hpo_client.diseases_for_phenotype = AsyncMock(return_value=[disease])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)

    ot_client = MagicMock()
    ot_client.associated_targets = AsyncMock(return_value=[target])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", ot_client
    )

    async def fake_omim(disease_id: str) -> str | None:
        return "MONDO:0001"

    monkeypatch.setattr("alphafold_sovereign.tools.disease._omim_to_mondo", fake_omim)

    out = await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert parsed["diseases_found"] == 1


async def test_phenotype_to_structures_uses_mondo_xref(monkeypatch: pytest.MonkeyPatch) -> None:
    """When HPO supplies a MONDO xref, use it directly and skip OMIM→MONDO."""
    disease = DiseaseByPhenotype(
        disease_id="OMIM:1", disease_name="D1", hpo_id="HP:0001", mondo_id="MONDO:0001"
    )
    hpo_client = MagicMock()
    hpo_client.diseases_for_phenotype = AsyncMock(return_value=[disease])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)

    ot_client = MagicMock()
    ot_client.associated_targets = AsyncMock(return_value=[_evidence_score(uniprot="P9")])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", ot_client
    )

    async def boom_omim(disease_id: str) -> str | None:
        raise AssertionError("_omim_to_mondo must not be called when mondo_id is present")

    monkeypatch.setattr("alphafold_sovereign.tools.disease._omim_to_mondo", boom_omim)

    out = await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    # Open Targets was queried with the HPO-provided MONDO id directly.
    assert ot_client.associated_targets.await_args.args[0] == "MONDO:0001"


async def test_phenotype_to_structures_skips_bad_mondo(monkeypatch: pytest.MonkeyPatch) -> None:
    disease_a = _disease_by_phenotype(disease_id="OMIM:1", name="D1")
    disease_b = _disease_by_phenotype(disease_id="OMIM:2", name="D2")

    hpo_client = MagicMock()
    hpo_client.diseases_for_phenotype = AsyncMock(return_value=[disease_a, disease_b])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)

    ot_client = MagicMock()
    # First call succeeds, second raises
    ot_client.associated_targets = AsyncMock(
        side_effect=[[_evidence_score()], RuntimeError("ot err")]
    )
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", ot_client
    )

    call_count = {"n": 0}

    async def fake_omim(disease_id: str) -> str | None:
        call_count["n"] += 1
        if call_count["n"] == 1:
            return "MONDO:0001"
        return None  # skip

    monkeypatch.setattr("alphafold_sovereign.tools.disease._omim_to_mondo", fake_omim)

    out = await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"


async def test_phenotype_to_structures_exception_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    disease_a = _disease_by_phenotype(disease_id="OMIM:1", name="D1")

    hpo_client = MagicMock()
    hpo_client.diseases_for_phenotype = AsyncMock(return_value=[disease_a])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)

    ot_client = MagicMock()
    ot_client.associated_targets = AsyncMock(side_effect=RuntimeError("ot err"))
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", ot_client
    )

    async def fake_omim(disease_id: str) -> str | None:
        return "MONDO:0001"

    monkeypatch.setattr("alphafold_sovereign.tools.disease._omim_to_mondo", fake_omim)

    out = await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001"))
    parsed = json.loads(out.split("---")[0].strip())
    # The only disease's Open Targets lookup raised. That is a retrieval
    # failure, and the result says so; it used to answer "success" with no
    # diseases, which read as a phenotype without targets.
    assert parsed["status"] == "error"
    assert parsed["diseases_found"] == 0
    assert (parsed["diseases_annotated"], parsed["diseases_failed"]) == (1, 1)
    assert parsed["failed_lookups"] == [
        {
            "disease_id": "OMIM:1",
            "disease_name": "D1",
            "step": "open_targets",
            "reason": "RuntimeError: ot err",
        }
    ]
    assert "retrieval failure, not evidence" in parsed["error"]


async def test_phenotype_to_structures_skipped_when_mondo_is_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disease_a = _disease_by_phenotype(disease_id="OMIM:1", name="D1")

    hpo_client = MagicMock()
    hpo_client.diseases_for_phenotype = AsyncMock(return_value=[disease_a])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)

    ot_client = MagicMock()
    ot_client.associated_targets = AsyncMock(return_value=[])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", ot_client
    )

    # asyncio.gather with return_exceptions catches RuntimeError from _omim_to_mondo
    async def fake_omim(disease_id: str) -> str | None:
        raise RuntimeError("conv fail")

    monkeypatch.setattr("alphafold_sovereign.tools.disease._omim_to_mondo", fake_omim)

    out = await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001"))
    parsed = json.loads(out.split("---")[0].strip())
    # The MONDO lookup raised, so the disease never reached Open Targets. It
    # is reported as a failed lookup, not dropped.
    assert parsed["status"] == "error"
    assert parsed["diseases_found"] == 0
    assert parsed["failed_lookups"] == [
        {
            "disease_id": "OMIM:1",
            "disease_name": "D1",
            "step": "mondo_resolution",
            "reason": "RuntimeError: conv fail",
        }
    ]
    ot_client.associated_targets.assert_not_called()


def _phenotype_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    *,
    diseases: list[DiseaseByPhenotype],
    mondo: dict[str, Any],
    targets: dict[str, Any],
) -> MagicMock:
    """Patch HPO, the MONDO resolution and Open Targets for one pipeline run.

    ``mondo`` maps a disease id to its MONDO id, ``None`` or an exception to
    raise. ``targets`` maps a MONDO id to a target list or an exception.
    """
    hpo_client = MagicMock()
    hpo_client.diseases_for_phenotype = AsyncMock(return_value=diseases)
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.HPOClient", hpo_client)

    async def associated_targets(mondo_id: str, *, limit: int) -> Any:
        outcome = targets[mondo_id]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    ot_client = MagicMock()
    ot_client.associated_targets = AsyncMock(side_effect=associated_targets)
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", ot_client
    )

    async def fake_omim(disease_id: str) -> str | None:
        outcome = mondo[disease_id]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome  # type: ignore[no-any-return]

    monkeypatch.setattr("alphafold_sovereign.tools.disease._omim_to_mondo", fake_omim)
    return ot_client


def _accounted_for(parsed: dict[str, Any]) -> bool:
    """Every annotated disease is in exactly one of the three places."""
    return bool(
        parsed["diseases_annotated"]
        == parsed["diseases_found"] + parsed["diseases_unmapped"] + parsed["diseases_failed"]
        and parsed["diseases_found"] == len(parsed["result"])
        and parsed["diseases_unmapped"] == len(parsed["unmapped_diseases"])
        and parsed["diseases_failed"] == len(parsed["failed_lookups"])
    )


async def test_phenotype_to_structures_one_failed_disease_makes_the_result_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The defect this guards: a failed lookup used to vanish from a "success"."""
    _phenotype_pipeline(
        monkeypatch,
        diseases=[
            _disease_by_phenotype(disease_id="OMIM:1", name="D1"),
            _disease_by_phenotype(disease_id="OMIM:2", name="D2"),
        ],
        mondo={"OMIM:1": "MONDO:0001", "OMIM:2": "MONDO:0002"},
        targets={"MONDO:0001": [_evidence_score(uniprot="P9")], "MONDO:0002": RuntimeError("503")},
    )
    parsed, footer = _split(
        await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001"))
    )
    assert parsed["status"] == "partial"
    assert [entry["disease_id"] for entry in parsed["result"]] == ["OMIM:1"]
    assert parsed["result"][0]["targets"][0]["uniprot_id"] == "P9"
    assert parsed["failed_lookups"] == [
        {
            "disease_id": "OMIM:2",
            "disease_name": "D2",
            "step": "open_targets",
            "reason": "RuntimeError: 503",
        }
    ]
    assert parsed["unmapped_diseases"] == []
    assert _accounted_for(parsed)
    assert "error" not in parsed
    assert "hpo=JAX-HPO" in footer


async def test_phenotype_to_structures_unmapped_disease_is_listed_and_is_not_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ot_client = _phenotype_pipeline(
        monkeypatch,
        diseases=[
            _disease_by_phenotype(disease_id="OMIM:1", name="D1"),
            _disease_by_phenotype(disease_id="OMIM:2", name="D2"),
        ],
        mondo={"OMIM:1": "MONDO:0001", "OMIM:2": None},
        targets={"MONDO:0001": []},
    )
    parsed, _ = _split(await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001")))
    assert parsed["status"] == "success"
    assert parsed["unmapped_diseases"] == [{"disease_id": "OMIM:2", "disease_name": "D2"}]
    assert parsed["failed_lookups"] == []
    # A disease whose lookup answered with no targets stays in the result.
    assert parsed["result"] == [{"disease_id": "OMIM:1", "disease_name": "D1", "targets": []}]
    assert _accounted_for(parsed)
    assert ot_client.associated_targets.await_count == 1


async def test_phenotype_to_structures_failure_beside_an_unmapped_disease_is_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _phenotype_pipeline(
        monkeypatch,
        diseases=[
            _disease_by_phenotype(disease_id="OMIM:1", name="D1"),
            _disease_by_phenotype(disease_id="OMIM:2", name="D2"),
        ],
        mondo={"OMIM:1": RuntimeError("OLS down"), "OMIM:2": None},
        targets={},
    )
    parsed, _ = _split(await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001")))
    assert parsed["status"] == "partial"
    assert parsed["diseases_found"] == 0
    assert [entry["step"] for entry in parsed["failed_lookups"]] == ["mondo_resolution"]
    assert [entry["disease_id"] for entry in parsed["unmapped_diseases"]] == ["OMIM:2"]
    assert _accounted_for(parsed)


async def test_phenotype_to_structures_every_disease_failed_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _phenotype_pipeline(
        monkeypatch,
        diseases=[
            _disease_by_phenotype(disease_id="OMIM:1", name="D1"),
            _disease_by_phenotype(disease_id="OMIM:2", name="D2"),
        ],
        mondo={"OMIM:1": RuntimeError("OLS down"), "OMIM:2": "MONDO:0002"},
        targets={"MONDO:0002": TimeoutError("slow")},
    )
    parsed, _ = _split(await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001")))
    assert parsed["status"] == "error"
    assert parsed["result"] == []
    assert sorted(entry["step"] for entry in parsed["failed_lookups"]) == [
        "mondo_resolution",
        "open_targets",
    ]
    assert "all 2 annotated diseases failed" in parsed["error"]
    assert _accounted_for(parsed)


async def test_phenotype_to_structures_phenotype_without_diseases_is_an_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _phenotype_pipeline(monkeypatch, diseases=[], mondo={}, targets={})
    parsed, _ = _split(await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001")))
    assert parsed["status"] == "success"
    assert parsed["diseases_annotated"] == 0
    assert parsed["result"] == []
    assert _accounted_for(parsed)
    assert "error" not in parsed


async def test_phenotype_to_structures_outer_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Boom:
        async def __aenter__(self) -> Any:
            raise RuntimeError("ctx fail")

        async def __aexit__(self, *_: object) -> None:
            return None

    monkeypatch.setattr("alphafold_sovereign.tools.disease.HPOClient", lambda *a, **kw: _Boom())
    with pytest.raises(ToolError):
        await phenotype_to_structures(PhenotypeToStructureInput(hpo_id="HP:0001"))


# ---------------------------------------------------------------------------
# compare_disease_target_overlap
# ---------------------------------------------------------------------------


async def test_compare_disease_target_overlap_success(monkeypatch: pytest.MonkeyPatch) -> None:
    t_shared = _evidence_score(ensembl_id="ENSG_SHARED", gene="SH", uniprot="PU1")
    t_a_only = _evidence_score(ensembl_id="ENSG_A_ONLY", gene="OA", uniprot="PU2")
    t_b_only = _evidence_score(ensembl_id="ENSG_B_ONLY", gene="OB", uniprot="PU3")

    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(
        side_effect=[[t_shared, t_a_only], [t_shared, t_b_only]]
    )
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await compare_disease_target_overlap(
        DiseaseSimilarityInput(mondo_id_a="MONDO:0001", mondo_id_b="MONDO:0002")
    )
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert parsed["shared_target_count"] == 1
    assert parsed["unique_to_a_count"] == 1


async def test_compare_disease_target_overlap_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(side_effect=[[], []])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    out = await compare_disease_target_overlap(
        DiseaseSimilarityInput(mondo_id_a="MONDO:0001", mondo_id_b="MONDO:0002")
    )
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"
    assert parsed["jaccard_similarity"] == 0.0


async def test_compare_disease_target_overlap_error(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(side_effect=RuntimeError("fail"))
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    with pytest.raises(ToolError):
        await compare_disease_target_overlap(
            DiseaseSimilarityInput(mondo_id_a="MONDO:0001", mondo_id_b="MONDO:0002")
        )


@pytest.mark.parametrize(
    ("found_a", "found_b", "unknown"),
    [
        (False, True, ["MONDO:0001"]),
        (True, False, ["MONDO:0002"]),
        (False, False, ["MONDO:0001", "MONDO:0002"]),
    ],
)
async def test_compare_disease_target_overlap_reports_an_unknown_disease(
    monkeypatch: pytest.MonkeyPatch, found_a: bool, found_b: bool, unknown: list[str]
) -> None:
    """An overlap with a disease Open Targets does not hold is not a Jaccard of 0."""

    def _answer(found: bool, disease_id: str) -> Any:
        if found:
            return [_evidence_score(ensembl_id="ENSG_X", gene="X", uniprot="PX")]
        return DiseaseNotFoundError(f"Open Targets has no disease {disease_id}")

    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(
        side_effect=[_answer(found_a, "MONDO_0001"), _answer(found_b, "MONDO_0002")]
    )
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    parsed = json.loads(
        await compare_disease_target_overlap(
            DiseaseSimilarityInput(mondo_id_a="MONDO:0001", mondo_id_b="MONDO:0002")
        )
    )

    assert parsed["status"] == "not_found"
    assert parsed["not_in_open_targets"] == unknown
    assert "jaccard_similarity" not in parsed
    assert all(
        c.kwargs["require_known"] is True for c in mock_client.associated_targets.await_args_list
    )


async def test_compare_disease_target_overlap_failure_outranks_an_unknown_disease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_client = MagicMock()
    mock_client.associated_targets = AsyncMock(
        side_effect=[DiseaseNotFoundError("no disease"), RuntimeError("ot down")]
    )
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    with pytest.raises(ToolError, match="ot down"):
        await compare_disease_target_overlap(
            DiseaseSimilarityInput(mondo_id_a="MONDO:0001", mondo_id_b="MONDO:0002")
        )


# ---------------------------------------------------------------------------
# resolve_icd10_to_mondo
# ---------------------------------------------------------------------------


async def test_resolve_icd10_success(monkeypatch: pytest.MonkeyPatch) -> None:
    result = MagicMock()
    result.to_dict.return_value = {"mondo_id": "MONDO:0001"}
    mock_client = MagicMock()
    mock_client.from_icd10 = AsyncMock(return_value=[result])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_client)

    out = await resolve_icd10_to_mondo(ICD10ToMONDOInput(icd10_code="I21.0"))
    parsed = json.loads(out.split("---")[0].strip())
    assert parsed["status"] == "success"


async def test_resolve_icd10_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_client = MagicMock()
    mock_client.from_icd10 = AsyncMock(return_value=[])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_client)

    out = await resolve_icd10_to_mondo(ICD10ToMONDOInput(icd10_code="Z99"))
    parsed = json.loads(out)
    assert parsed["status"] == "not_found"


async def test_resolve_icd10_error(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_client = MagicMock()
    mock_client.from_icd10 = AsyncMock(side_effect=RuntimeError("err"))
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_client)

    with pytest.raises(ToolError):
        await resolve_icd10_to_mondo(ICD10ToMONDOInput(icd10_code="X99"))


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


async def test_fetch_clinvar_uses_hgvs_results(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_cv = MagicMock()
    mock_cv.search_by_hgvs = AsyncMock(
        return_value=[{"variation_id": "1", "exact_change_match": True}]
    )
    mock_cv.search_gene = AsyncMock(return_value=[])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.ClinVarClient", mock_cv)

    out = await _fetch_clinvar("BRCA1:c.181T>G", "BRCA1")
    assert out == {"variation_id": "1", "exact_change_match": True}


async def test_fetch_clinvar_no_match_does_not_fall_back_to_gene(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AF-01: an empty HGVS search must not be filled with some other
    pathogenic record from the same gene."""
    mock_cv = MagicMock()
    mock_cv.search_by_hgvs = AsyncMock(return_value=[])
    mock_cv.search_gene = AsyncMock(return_value=[{"variation_id": "2"}])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.ClinVarClient", mock_cv)

    out = await _fetch_clinvar("BRCA1:c.181T>G", "BRCA1")
    assert out == {}
    mock_cv.search_gene.assert_not_awaited()


async def test_fetch_clinvar_non_exact_hit_does_not_use_gene_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AF-01: BRCA1:c.182A>G does not exist in ClinVar; a real gene-scoped
    esearch for it returns nearby variants instead (observed live: c.314A>G
    Benign, c.566A>G Uncertain significance). Neither the nearby top hit nor
    a gene-level record is this variant, so nothing is attributed."""
    mock_cv = MagicMock()
    mock_cv.search_by_hgvs = AsyncMock(
        return_value=[
            {"variation_id": "1", "classification": "Benign", "exact_change_match": False}
        ]
    )
    mock_cv.search_gene = AsyncMock(
        return_value=[{"variation_id": "2", "classification": "Likely pathogenic"}]
    )
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.ClinVarClient", mock_cv)

    out = await _fetch_clinvar("BRCA1:c.182A>G", "BRCA1")
    assert out == {}
    mock_cv.search_gene.assert_not_awaited()


async def test_fetch_clinvar_requires_match_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unstamped row cannot establish variant identity (fail closed)."""
    mock_cv = MagicMock()
    mock_cv.search_by_hgvs = AsyncMock(return_value=[{"variation_id": "1"}])
    mock_cv.search_gene = AsyncMock(return_value=[{"variation_id": "2"}])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.ClinVarClient", mock_cv)

    assert await _fetch_clinvar("BRCA1:c.181T>G", "BRCA1") == {}
    mock_cv.search_gene.assert_not_awaited()


async def test_fetch_clinvar_no_results(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_cv = MagicMock()
    mock_cv.search_by_hgvs = AsyncMock(return_value=[])
    mock_cv.search_gene = AsyncMock(return_value=[])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.ClinVarClient", mock_cv)

    out = await _fetch_clinvar("X:c.1T>G", "X")
    assert out == {}


async def test_fetch_clinvar_no_gene_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    """With an empty gene_symbol and no HGVS hit, search_gene is never used."""
    mock_cv = MagicMock()
    mock_cv.search_by_hgvs = AsyncMock(return_value=[])
    mock_cv.search_gene = AsyncMock(return_value=[{"a": 1}])  # would be wrong path
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.ClinVarClient", mock_cv)

    out = await _fetch_clinvar("X:c.1T>G", "")
    assert out == {}
    mock_cv.search_gene.assert_not_called()


async def test_fetch_gnomad(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_gn = MagicMock()
    mock_gn.gene_constraint = AsyncMock(return_value={"loeuf": 0.5})
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.GnomADClient", mock_gn)

    out = await _fetch_gnomad("x", "BRCA1")
    assert out == {"loeuf": 0.5}


async def test_fetch_disease_context() -> None:
    out = await _fetch_disease_context("BRCA1")
    assert "BRCA1" in out["note"]


async def test_omim_to_mondo_success(monkeypatch: pytest.MonkeyPatch) -> None:
    hit = MagicMock(mondo_id="MONDO:0001")
    mock_mc = MagicMock()
    mock_mc.from_omim = AsyncMock(return_value=[hit])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_mc)

    out = await _omim_to_mondo("OMIM:1234")
    assert out == "MONDO:0001"


async def test_omim_to_mondo_empty_id() -> None:
    assert await _omim_to_mondo("") is None


async def test_omim_to_mondo_no_results(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_mc = MagicMock()
    mock_mc.from_omim = AsyncMock(return_value=[])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_mc)

    out = await _omim_to_mondo("OMIM:9999")
    assert out is None


async def test_omim_to_mondo_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Boom:
        async def __aenter__(self) -> Any:
            raise RuntimeError("err")

        async def __aexit__(self, *_: object) -> None:
            return None

    monkeypatch.setattr("alphafold_sovereign.tools.disease.MONDOClient", lambda *a, **kw: _Boom())
    # A failed lookup raises: ``None`` is reserved for "MONDO has no single
    # term for this identifier", which is an answer.
    with pytest.raises(RuntimeError, match="err"):
        await _omim_to_mondo("OMIM:9999")


def test_get_ot_client_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    """_get_ot_client creates a singleton OpenTargetsClient."""
    from alphafold_sovereign.tools.disease import _get_ot_client

    monkeypatch.setattr("alphafold_sovereign.tools.disease._OT_SINGLETON", None)
    client = _get_ot_client()
    assert client is not None
    assert _get_ot_client() is client


async def test_uniprot_to_ensembl_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """Singleton OT client resolves UniProt to Ensembl via resolve_target."""
    mock_ot = MagicMock()
    mock_ot.resolve_target = AsyncMock(
        return_value={"ensembl_id": "ENSG00000012048", "symbol": "BRCA1"}
    )
    monkeypatch.setattr("alphafold_sovereign.tools.disease._get_ot_client", lambda: mock_ot)
    out = await _uniprot_to_ensembl("P38398")
    assert out == "ENSG00000012048"


async def test_uniprot_to_ensembl_no_match(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_ot = MagicMock()
    mock_ot.resolve_target = AsyncMock(return_value={})
    monkeypatch.setattr("alphafold_sovereign.tools.disease._get_ot_client", lambda: mock_ot)
    out = await _uniprot_to_ensembl("P00001")
    assert out == ""


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("oops"),
        ValueError("Open Targets mapIds response is missing a valid mapping"),
        AmbiguousTargetError("Open Targets target mapping is ambiguous"),
    ],
)
async def test_uniprot_to_ensembl_does_not_hide_a_failed_mapping(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Only "no target" is an empty answer; a failure is not evidence of absence."""
    mock_ot = MagicMock()
    mock_ot.resolve_target = AsyncMock(side_effect=failure)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._get_ot_client", lambda: mock_ot)
    with pytest.raises(type(failure)):
        await _uniprot_to_ensembl("P00001")


async def test_get_target_diseases_reports_an_unknown_ensembl_id_as_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller-supplied Ensembl ID that Open Targets lacks is not a target without diseases."""
    mock_client = MagicMock()
    mock_client.associated_diseases = AsyncMock(
        side_effect=TargetNotFoundError("Open Targets has no target ENSG00000000000")
    )
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", mock_client
    )

    parsed = json.loads(
        await get_target_diseases(
            TargetDiseaseInput(uniprot_id="P38398", ensembl_id="ENSG00000000000")
        )
    )

    assert parsed["status"] == "not_found"
    assert parsed["ensembl_id"] == "ENSG00000000000"
    assert "not evidence that the protein has no disease associations" in parsed["message"]
    assert "total_returned" not in parsed
    assert mock_client.associated_diseases.await_args.kwargs["require_known"] is True


async def test_get_target_diseases_reports_an_unmapped_accession_as_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock_ot = MagicMock()
    mock_ot.resolve_target = AsyncMock(return_value={})
    monkeypatch.setattr("alphafold_sovereign.tools.disease._get_ot_client", lambda: mock_ot)
    associations = MagicMock()
    associations.associated_diseases = AsyncMock(return_value=[])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", associations
    )

    parsed = json.loads(await get_target_diseases(TargetDiseaseInput(uniprot_id="P0A7V0")))

    assert parsed["status"] == "not_found"
    assert parsed["uniprot_id"] == "P0A7V0"
    assert "not evidence that the protein has none" in parsed["message"]
    assert "total_returned" not in parsed
    assert "diseases" not in parsed
    associations.associated_diseases.assert_not_awaited()


@pytest.mark.parametrize(
    ("failure", "text"),
    [
        (RuntimeError("upstream down"), "upstream down"),
        (AmbiguousTargetError("Open Targets target mapping is ambiguous"), "ambiguous"),
    ],
)
async def test_get_target_diseases_raises_when_the_mapping_fails(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, text: str
) -> None:
    mock_ot = MagicMock()
    mock_ot.resolve_target = AsyncMock(side_effect=failure)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._get_ot_client", lambda: mock_ot)
    associations = MagicMock()
    associations.associated_diseases = AsyncMock(return_value=[])
    _patch_client_class(
        monkeypatch, "alphafold_sovereign.tools.disease.OpenTargetsClient", associations
    )

    with pytest.raises(ToolError, match=text):
        await get_target_diseases(TargetDiseaseInput(uniprot_id="P38398"))
    associations.associated_diseases.assert_not_awaited()


# ---------------------------------------------------------------------------
# COMMON_DISEASE_ROOTS sanity
# ---------------------------------------------------------------------------


def test_common_disease_roots_categories() -> None:
    expected = {
        "cardiovascular",
        "oncology",
        "neurodegeneration",
        "metabolic",
        "autoimmune",
        "respiratory",
        "infectious",
        "psychiatric",
        "rare",
    }
    assert expected.issubset(COMMON_DISEASE_ROOTS.keys())


async def test_omim_to_mondo_orphanet_xref(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_mc = MagicMock()
    mock_mc.from_orphanet = AsyncMock(return_value=[MagicMock(mondo_id="MONDO:0001")])
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_mc)
    assert await _omim_to_mondo("ORPHA:79318") == "MONDO:0001"


async def test_omim_to_mondo_rejects_ambiguous_or_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await _omim_to_mondo("UNTRUSTED:79318") is None
    assert await _omim_to_mondo("OMIM:not_numeric") is None
    mock_mc = MagicMock()
    mock_mc.from_omim = AsyncMock(
        return_value=[MagicMock(mondo_id="MONDO:0001"), MagicMock(mondo_id="MONDO:0002")]
    )
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.MONDOClient", mock_mc)
    assert await _omim_to_mondo("OMIM:79318") is None


async def test_fetch_clinvar_candidate_is_not_clinical_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gene-only title can be surfaced but cannot lend its classification."""
    mock_cv = MagicMock()
    mock_cv.search_by_hgvs = AsyncMock(
        return_value=[
            {
                "variation_id": "900001",
                "name": "NM_007294.4(BRCA1):c.181T>G",
                "classification": "Pathogenic",
                "exact_change_match": False,
                "candidate_change_match": True,
            }
        ]
    )
    _patch_client_class(monkeypatch, "alphafold_sovereign.tools.disease.ClinVarClient", mock_cv)
    out = await _fetch_clinvar("BRCA1:c.181T>G", "BRCA1")
    assert out == {
        "clinvar_unverified_candidate": {
            "variation_id": "900001",
            "name": "NM_007294.4(BRCA1):c.181T>G",
            "identity_status": "candidate_text_not_allele_verified",
        }
    }
    assert "classification" not in out


async def test_triage_transcript_only_resolves_gene_only_after_clinvar_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A versioned transcript need not include a redundant parenthetical gene."""
    queried: list[str] = []

    async def fake_clinvar(hgvs: str, gene: str) -> dict[str, Any]:
        assert gene == ""
        return {
            "variation_id": "900001",
            "gene_symbol": "BRCA1",
            "classification": "Pathogenic",
            "exact_change_match": True,
        }

    async def fake_gnomad(hgvs: str, gene: str) -> dict[str, Any]:
        queried.append(gene)
        return {"loeuf": 0.7}

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", fake_clinvar)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_gnomad", fake_gnomad)
    out = await triage_variant_3d(
        VariantTriageInput(
            hgvs="NM_007294.4:c.181T>G",
            include_structure=False,
            include_disease_context=False,
        )
    )
    report = json.loads(out.split("---", 1)[0])
    assert queried == ["BRCA1"]
    assert report["gene_symbol"] == "BRCA1"
    assert report["sources_queried"] == ["ClinVar", "gnomAD"]
    assert report["data_sources_status"] == {"clinvar": "ok", "gnomad": "ok"}


@pytest.mark.parametrize(
    ("result", "expected_candidate"),
    [
        ({"classification": "Pathogenic", "gene_symbol": "BRCA1"}, None),
        (
            {
                "classification": "Pathogenic",
                "gene_symbol": "BRCA1",
                "exact_change_match": False,
            },
            None,
        ),
        (
            {
                "classification": "Pathogenic",
                "gene_symbol": "BRCA1",
                "clinvar_unverified_candidate": {
                    "variation_id": "900001",
                    "name": "NM_007294.4(BRCA1):c.181T>G",
                },
            },
            {
                "variation_id": "900001",
                "name": "NM_007294.4(BRCA1):c.181T>G",
            },
        ),
    ],
)
async def test_unverified_transcript_result_cannot_attribute_clinvar_or_gene(
    monkeypatch: pytest.MonkeyPatch,
    result: dict[str, Any],
    expected_candidate: dict[str, str] | None,
) -> None:
    async def unverified_record(hgvs: str, gene: str) -> dict[str, Any]:
        assert gene == ""
        return result

    async def forbid_gnomad(hgvs: str, gene: str) -> dict[str, Any]:
        raise AssertionError("unverified ClinVar result attempted gene-level retrieval")

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", unverified_record)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_gnomad", forbid_gnomad)
    out = await triage_variant_3d(
        VariantTriageInput(
            hgvs="NM_999999.1:c.42A>G",
            include_structure=False,
            include_disease_context=False,
        )
    )
    report = json.loads(out.split("---", 1)[0])
    assert report["gene_symbol"] == ""
    assert report["pathogenicity_tier"] == "NOT_ASSESSED"
    assert report["pathogenicity"]["clinvar_classification"] == "Not provided"
    assert report["data_sources_status"]["gnomad"] == "skipped_no_verified_gene"
    assert report["clinvar_unverified_candidate"] == expected_candidate


@pytest.mark.parametrize("bad_gene", [None, "", "  ", 99])
async def test_exact_transcript_requires_usable_gene_for_gene_level_lookup(
    monkeypatch: pytest.MonkeyPatch, bad_gene: Any
) -> None:
    async def exact_record(hgvs: str, gene: str) -> dict[str, Any]:
        return {
            "exact_change_match": True,
            "gene_symbol": bad_gene,
            "classification": "Not provided",
        }

    async def forbid_gnomad(hgvs: str, gene: str) -> dict[str, Any]:
        raise AssertionError("invalid gene requested")

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", exact_record)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_gnomad", forbid_gnomad)
    out = await triage_variant_3d(
        VariantTriageInput(hgvs="NM_999999.1:c.42A>G", include_structure=False)
    )
    report = json.loads(out.split("---", 1)[0])
    assert report["gene_symbol"] == ""
    assert report["data_sources_status"]["gnomad"] == "skipped_no_verified_gene"


async def test_triage_unmatched_transcript_does_not_guess_gnomad_gene(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_match(hgvs: str, gene: str) -> dict[str, Any]:
        return {}

    async def must_not_call(hgvs: str, gene: str) -> dict[str, Any]:
        raise AssertionError("guessed gene from unverified transcript")

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", no_match)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_gnomad", must_not_call)
    out = await triage_variant_3d(
        VariantTriageInput(hgvs="NM_007294.3:c.181T>G", include_structure=False)
    )
    report = json.loads(out.split("---", 1)[0])
    assert report["sources_queried"] == ["ClinVar"]
    assert report["pathogenicity_tier"] == "NOT_ASSESSED"
    assert report["data_sources_status"] == {
        "clinvar": "no_data",
        "gnomad": "skipped_no_verified_gene",
    }


@pytest.mark.parametrize(
    ("outcome", "expected_status", "expected_reason"),
    [
        ("exception", "failed", "RuntimeError: fabricated retrieval outage"),
        ("malformed", "invalid_response", "expected a JSON object, received list"),
    ],
)
async def test_synthetic_transcript_lookup_without_gene_handles_failure(
    monkeypatch: pytest.MonkeyPatch, outcome: str, expected_status: str, expected_reason: str
) -> None:
    """A transcript lookup failure never causes a guessed gene-level request."""

    async def fake_clinvar(hgvs: str, gene: str) -> Any:
        assert gene == ""
        if outcome == "exception":
            raise RuntimeError("fabricated retrieval outage")
        return ["fabricated invalid response"]

    async def forbid_gene_fetch(hgvs: str, gene: str) -> dict[str, Any]:
        raise AssertionError("unverified transcript must not trigger gene lookup")

    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_clinvar", fake_clinvar)
    monkeypatch.setattr("alphafold_sovereign.tools.disease._fetch_gnomad", forbid_gene_fetch)
    output = await triage_variant_3d(
        VariantTriageInput(hgvs="NM_999999.1:c.42A>G", include_structure=False)
    )
    report = json.loads(output.split("---", 1)[0])
    assert report["status"] == "error"
    assert report["error"].startswith("Every attempted evidence lookup failed (clinvar), ")
    assert report["gene_symbol"] == ""
    assert report["data_sources_status"] == {
        "clinvar": expected_status,
        "gnomad": "skipped_no_verified_gene",
    }
    assert report["lookup_summary"] == {
        "attempted": ["clinvar"],
        "answered": [],
        "failed": ["clinvar"],
        "skipped": ["gnomad"],
        "failure_reasons": {"clinvar": expected_reason},
    }
