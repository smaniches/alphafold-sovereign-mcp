# Installation

**Supported runtime:** Python 3.11 or newer (CI-verified on 3.11–3.13).
Python 3.10 reached upstream end of life on 1 October 2026 and is no longer
supported. The distribution requires the patched DNS dependency
`dnspython>=2.9.0`. The optional docs extra requires `pillow>=13.0.0`.

## Quick install (PyPI)

`alphafold-sovereign-mcp` is published on PyPI:

```bash
pip install alphafold-sovereign-mcp
```

Or run without installing using `uvx`:

```bash
uvx alphafold-sovereign-mcp
```

A signed wheel and sdist are attached to every GitHub Release with
SLSA L3 build provenance and Sigstore (`cosign`) signatures.  Verify
the supply chain with `scripts/replicate.sh`.

## Install from source

```bash
git clone https://github.com/smaniches/alphafold-sovereign-mcp
cd alphafold-sovereign-mcp
uv pip install -e .
```

With persistent-homology TDA (requires `gudhi`):

```bash
uv pip install -e ".[tda]"
```

## Verify the install

<!-- x-release-please-start-version -->
```bash
alphafold-sovereign --version       # → 1.6.0
alphafold-sovereign --self-test     # → SELF-TEST PASS
```
<!-- x-release-please-end-version -->

`--self-test` boots the server in offline mode and exercises the
deterministic logic of the ACMG helpers against a built-in BRCA1
c.5266dupC fixture. It does **not** make any network calls. Returns
exit code 0 on PASS, non-zero on FAIL.

## Configure Claude Desktop

Add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "alphafold-sovereign": {
      "command": "alphafold-sovereign-mcp",
      "args": []
    }
  }
}
```

Restart Claude Desktop and the tools become available in
conversations. See [Examples](examples/index.md) for what a session
looks like.

## Offline / air-gap mode

Set `ALPHAFOLD_OFFLINE=1` to refuse all outbound HTTP. The
knowledge-graph tools still answer from the local SQLite store. Tools
that query an upstream service have no local cache. Depending on the
tool, the call fails with an error or returns a result that reports the
affected lookups as failed or not assessed.

The structure tools do not all report a blocked AlphaFold DB request the
same way:

- `get_protein_structure`, `analyze_structural_confidence`,
  `compute_topology_fingerprint`, `score_binding_pocket_geometry` and
  `detect_intrinsically_disordered` return
  `retrieval_status: "request_failed"`, which is not a statement that no
  model exists.
- `compare_proteins_topologically` returns no `retrieval_status`. It
  lists each accession under `proteins_failed`, with the reason the
  request failed.
- `find_evolutionary_structural_shifts` queries Ensembl first, and the
  call fails with an error when that request is blocked. If Ensembl is
  allowlisted in `ALPHAFOLD_ALLOW_HOSTS` and AlphaFold DB is not, it
  returns sequence identity only and does not say that the AlphaFold DB
  request was blocked.

```bash
ALPHAFOLD_OFFLINE=1 alphafold-sovereign-mcp
```

## Excluding a source

Set `ALPHAFOLD_DISABLE_SOURCES=disgenet` to refuse every request to
DisGeNET before an HTTP client is created for it, whether or not a
`DISGENET_API_KEY` is configured. `disgenet` is the one source that can be
named today. The server does not start on any other value, so a misspelt
name is never read as an exclusion.

```bash
ALPHAFOLD_DISABLE_SOURCES=disgenet alphafold-sovereign-mcp
```

`generate_variant_clinical_report` and `synthesize_protein_dossier`, the
two tools that use DisGeNET, then report
`data_sources_status.disgenet: "disabled"`, hold no DisGeNET data, and
leave DisGeNET out of `data_sources` and the provenance stamp.

Without the setting, DisGeNET is queried only when `DISGENET_API_KEY` is
set. With no key the same two tools report `skipped_no_api_key` and send
nothing to DisGeNET.

A DisGeNET key is tied to a DisGeNET licence. Its publisher states that
the free academic licence covers non-commercial use only and that a
company needs a commercial licence
([DISGENET support article](https://support.disgenet.com/support/solutions/articles/202000087487-do-i-need-a-commercial-license-can-i-use-disgenet-data-in-my-product-),
read 2026-12-11). This setting does not assess the terms of any other
source.

## Settings

The server's own settings are these environment variables; there is no
configuration file, and none of them is required. The HTTP client also
honours the standard proxy variables, such as `HTTPS_PROXY`.

| Variable | Effect | When unset |
|---|---|---|
| `ALPHAFOLD_OFFLINE` | `1`, `true` or `yes` (any case) refuses every outbound request before a socket is opened, except to the hosts in `ALPHAFOLD_ALLOW_HOSTS`. | Online |
| `ALPHAFOLD_ALLOW_HOSTS` | Comma-separated host names that stay reachable when `ALPHAFOLD_OFFLINE` is set; case does not matter. It has no effect without `ALPHAFOLD_OFFLINE`: it does not restrict a server that is online. | No exceptions |
| `NCBI_API_KEY` | Sent to NCBI E-utilities with ClinVar requests, and raises the ClinVar request rate from 3 to 10 per second. | 3 requests per second, no key sent |
| `DISGENET_API_KEY` | Sent to DisGeNET, which requires a key for every endpoint (free registration). DisGeNET is queried only when it is set. | DisGeNET is not queried; the two tools that use it report `skipped_no_api_key` |
| `ALPHAFOLD_DISABLE_SOURCES` | Comma-separated sources the server must never contact; `disgenet` is the one supported value, and the server does not start on any other. See [Excluding a source](#excluding-a-source). | No source excluded |
| `ALPHAFOLD_RATE_LIMIT` | Requests per second to AlphaFold DB. Read once at startup; a value that is not a number stops the server from starting. | `5` |
| `ALPHAFOLD_KG_PATH` | Path of the SQLite knowledge-graph file. | `knowledge_graph.db` in the user data directory that `platformdirs` gives for `alphafold-sovereign` |
| `AFSMCP_DISABLE_KG_SEED` | Any value skips opening the knowledge-graph file at startup, so the file is created only when a knowledge-graph tool first uses it. Startup inserts no example rows either way. | The file is opened, and created if missing, at startup |

The two API keys are read from the environment only. They are sent to
their own service and to no other host; see the
[threat model](threat-model.md) (T05).
