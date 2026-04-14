# notebooklm-pack

Pack one or more repos into NotebookLM-safe source files.

The Rust binary scans repos, collects text, clusters related content, and
writes a `manifest.json` plus `source_*.txt` files that can be uploaded to a
NotebookLM notebook.

## Pack

```bash
cargo run -- /path/to/repo-list-or-scan-root /tmp/notebooklm-pack-output --max-sources 50
```

Inputs:
- a file containing one repo path per line, or
- a directory whose child entries are git repos

Outputs:
- `manifest.json`
- `source_01.txt`, `source_02.txt`, ...

## Companion Ingest

This repo also includes a companion ingest helper at
[`scripts/ingest_manifest.py`](scripts/ingest_manifest.py). It uploads an
existing `manifest.json` to NotebookLM using the external `notebooklm` CLI.

This keeps the Rust packer focused on packing, while still offering an
upstreamable manifest-to-notebook workflow.

### Features

- consumes `manifest.json` emitted by `notebooklm-pack`
- supports existing notebook ID or notebook URL targets
- can create a new notebook when only `--notebook-title` is provided
- supports bounded parallel uploads with `--upload-concurrency`
- records manifest-to-source linkage in JSON output

### Requirements

- a working `notebooklm` CLI on `PATH`, or `--notebooklm-cli /path/to/notebooklm`
- valid NotebookLM authentication for that CLI

### Example

```bash
python scripts/ingest_manifest.py \
  --manifest /tmp/notebooklm-pack-output/manifest.json \
  --notebook-url https://notebooklm.google.com/notebook/NOTEBOOK_ID \
  --upload-concurrency 3 \
  --output /tmp/notebooklm-ingest-result.json
```
