# Installing alphafold-sovereign-mcp

This is an MCP server distributed on PyPI as `alphafold-sovereign-mcp`. It runs
with [`uvx`](https://docs.astral.sh/uv/), which fetches and launches the server
in an isolated environment.

## One-line install and run

```
uvx alphafold-sovereign-mcp
```

## MCP client configuration

Add the following entry to your MCP client configuration (for example,
`mcpServers` in the client's JSON config):

```json
{
  "mcpServers": {
    "alphafold": {
      "command": "uvx",
      "args": ["alphafold-sovereign-mcp"]
    }
  }
}
```

## Environment variables

No environment variables are required; the configuration above launches the
server with sensible defaults. The following variables are optional:

- `ALPHAFOLD_OFFLINE` — set to `1`, `true`, or `yes` to refuse all outbound
  HTTP calls. The knowledge-graph tools still answer from the local SQLite
  store. Tools that query an upstream service have no local cache.
  Depending on the tool, the call fails with an error or returns a result
  that reports the affected lookups as failed or not assessed. Of the
  structure tools, `get_protein_structure`,
  `analyze_structural_confidence`, `compute_topology_fingerprint`,
  `score_binding_pocket_geometry` and `detect_intrinsically_disordered`
  report the blocked AlphaFold DB request as
  `retrieval_status: "request_failed"`, which is not a statement that no
  model exists. `compare_proteins_topologically` lists each accession
  under `proteins_failed` with the reason instead.
  `find_evolutionary_structural_shifts` queries Ensembl first and fails
  with an error when that request is blocked; with Ensembl allowlisted
  but not AlphaFold DB, it returns sequence identity only and does not
  say that the AlphaFold DB request was blocked.
- `ALPHAFOLD_ALLOW_HOSTS` — comma-separated host names that stay reachable
  when `ALPHAFOLD_OFFLINE` is set. It has no effect without
  `ALPHAFOLD_OFFLINE`: it does not restrict a server that is online.
- `ALPHAFOLD_DISABLE_SOURCES` — comma-separated sources the server must never
  contact. The one supported value is `disgenet`; the server does not start
  on any other. The two tools that use DisGeNET
  (`generate_variant_clinical_report`, `synthesize_protein_dossier`) then
  report `data_sources_status.disgenet: "disabled"`.
- `DISGENET_API_KEY` — your own DisGeNET API key. DisGeNET is queried only
  when this is set; without it those two tools report `skipped_no_api_key`
  and send DisGeNET nothing. The key is tied to a DisGeNET licence, whose
  terms restrict commercial use.
- `NCBI_API_KEY` — sent to NCBI E-utilities with ClinVar requests; raises the
  ClinVar request rate from 3 to 10 per second.
- `ALPHAFOLD_RATE_LIMIT` — requests per second to AlphaFold DB (default 5).
- `ALPHAFOLD_KG_PATH` — path of the SQLite knowledge-graph file.
- `AFSMCP_DISABLE_KG_SEED` — any value skips opening the knowledge-graph file
  at startup.

[Settings](docs/installation.md#settings) describes each one, with defaults.

## Verifying the install

```
uvx alphafold-sovereign-mcp --self-test
```
