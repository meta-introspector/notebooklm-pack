# notebooklm-pack

Pack one or more repos into NotebookLM-safe source files.

The Rust binary scans repos, collects text, clusters related content, and
writes a `manifest.json` plus `source_*.txt` files that can be uploaded to a
NotebookLM notebook.

Default pack behavior:
- includes text/code extensions such as `agda`, `lean`, `md`, `py`, `rs`, `txt`, and related config/script files
- excludes `json` by default because it tends to dominate token budget without helping notebook comprehension
- prints a pre-pack extension breakdown so large inputs are visible before clustering

## Pack

```bash
cargo run -- /path/to/repo-list-or-scan-root /tmp/notebooklm-pack-output --max-sources 50
```

Inputs:
- a file containing one repo path per line, or
- a git repo directory, or
- a directory whose child entries are git repos

Optional filters:

```bash
cargo run -- /path/to/repo \
  /tmp/notebooklm-pack-output \
  --include-ext json \
  --exclude-ext txt
```

- `--include-ext EXT` adds an extension to the default include set
- `--exclude-ext EXT` removes an extension from the include set

Outputs:
- `manifest.json`
- `source_01.txt`, `source_02.txt`, ...

## Companion Ingest

This repo also includes a companion ingest helper at
[`scripts/ingest_manifest.py`](scripts/ingest_manifest.py). It uploads an
existing `manifest.json` to NotebookLM using an external NotebookLM CLI.

This keeps the Rust packer focused on packing, while still offering an
upstreamable manifest-to-notebook workflow.

For a higher-level pack/query/ask workflow, use the repo-local operations helper:

- [`scripts/notebooklm_pack_ops.py`](scripts/notebooklm_pack_ops.py)
- [`scripts/notebooklm_pack_ops.md`](scripts/notebooklm_pack_ops.md)

### Features

- consumes `manifest.json` emitted by `notebooklm-pack`
- supports existing notebook ID or notebook URL targets
- can create a new notebook when only `--notebook-title` is provided
- supports bounded parallel uploads with `--upload-concurrency`
- records manifest-to-source linkage in JSON output

### Requirements

- Python 3
- a working NotebookLM CLI on `PATH`
- valid NotebookLM authentication for that CLI

Recommended current install:

```bash
uv tool install notebooklm-mcp-cli
```

That package installs the `nlm` executable used by the ingest helper.

Legacy compatibility:

- `scripts/ingest_manifest.py` prefers `nlm`
- it still accepts `--notebooklm-cli /path/to/executable`
- older `notebooklm` binaries remain supported when explicitly provided or present on `PATH`

### Example

```bash
python scripts/ingest_manifest.py \
  --manifest /tmp/notebooklm-pack-output/manifest.json \
  --notebook-url https://notebooklm.google.com/notebook/NOTEBOOK_ID \
  --upload-concurrency 3 \
  --output /tmp/notebooklm-ingest-result.json
```

### Pack Ops

The repo-local pack ops helper supports:

- pack + ingest
- notebook/source queries
- NotebookLM ask flows

Example:

```bash
python scripts/notebooklm_pack_ops.py query \
  --notebook-id NOTEBOOK_ID \
  --query-kind source-list
```
