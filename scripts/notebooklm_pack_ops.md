---
name: notebooklm-pack-ops
description: Pack repo text into NotebookLM-safe source files, ingest them into NotebookLM, and query notebook state or source status from any repo. Use when Codex needs to run sibling `notebooklm-pack`, enforce upload caps, create or populate a NotebookLM notebook, inspect source/artifact/status state, or retrieve notebook summaries and source guides.
---

# NotebookLM Pack Ops

## Overview

Use this skill to run a reusable NotebookLM source-pack and notebook-query loop.
It covers three jobs:

- build or normalize NotebookLM source packs
- ingest packed files into a notebook with safety guards
- query notebook, source, artifact, summary, history, and answer state afterward

## Workflow

1. Identify whether the user wants pack-and-ingest or notebook query.
2. Prefer the bundled script instead of rebuilding CLI glue inline.
3. Keep NotebookLM upload guards active:
   - `500000` words per source
   - `200 MiB` per local file
4. Treat the result as operational linkage only:
   - pack run
   - source hash
   - notebook id
   - source id
   - artifact/source status
5. Do not treat NotebookLM output as semantic authority by itself.
6. Expect heavier NotebookLM asks and notebook-wide queries to take at least
   30 seconds before returning. Do not treat that latency alone as failure.

## Pack And Ingest

Use the bundled script:

- `/home/c/.codex/skills/notebooklm-pack-ops/scripts/notebooklm_pack_ops.py`

Preferred modes:

- `pack-ingest` with `--run-pack` when the user wants to run sibling `notebooklm-pack`
- `pack-ingest` with `--manifest` when a pack manifest already exists

Important path rules:

- assume the current working directory is the target repo unless the user says otherwise
- allow `--notebooklm-pack-repo`, but otherwise let the script resolve:
  - `NOTEBOOKLM_PACK_REPO`
  - `../notebooklm-pack`
  - `./notebooklm-pack`
- allow `--notebooklm-cli`, but otherwise let the script resolve:
  - `NOTEBOOKLM_CLI`
  - `./.venv/bin/nlm`
  - `./.venv/bin/notebooklm`
  - `./notebooklm-py/.venv/bin/nlm`
  - `./notebooklm-py/.venv/bin/notebooklm`
  - `PATH`

Current preferred CLI:

- prefer the modern `nlm` executable from `notebooklm-mcp-cli`
- retain legacy `notebooklm` compatibility only when that binary is already present

Use dry-run first when:

- the pack is new
- the notebook target is ambiguous
- the repo size looks large

Use live execution when:

- the notebook id, notebook URL, or notebook title is clear
- the pack manifest is already bounded or the script will enforce the caps

## Query

Use the same bundled script with the `query` subcommand for:

- notebook source list
- artifact list
- NotebookLM status
- notebook summary
- notebook history
- per-source details
- per-source guide
- per-source fulltext

Prefer:

- `source-list` to confirm ingestion state
- `artifact-list` to inspect generated outputs
- `summary` for notebook-wide quick reading
- `history` to inspect prior question/answer flow when using the legacy CLI; current `nlm` may not expose history
- `source-guide` for per-source interpretation
- allow at least 30 seconds for notebook-wide history/summary reads before
  concluding they are hung

## Ask

Use the bundled script with the `ask` subcommand when an agent should defer an
actual question to NotebookLM.

Support:

- question text
- explicit notebook id or full notebook URL
- optional new conversation start
- optional conversation continuation
- optional source scoping
- optional JSON answer output with source references

Use this when the user wants NotebookLM to answer from the notebook, not when
the user only wants raw source state.

Operational expectation:

- notebook asks can take 30 seconds or longer on larger notebooks or more
  synthesis-heavy prompts
- wait for the response unless there is stronger evidence of failure than
  latency alone

## Output Expectations

For pack-ingest, expect:

- normalized `pack_run`
- `packed_sources`
- command plan
- optional execution block with notebook/source linkage

For query, expect:

- a small JSON record when the underlying CLI returns JSON
- plain text for summary or guide style commands

For ask, expect:

- plain text answer by default
- structured JSON when `--json` is requested

## Guardrails

- Keep the upload caps enabled unless the user explicitly wants different limits.
- Do not silently retry with unsafe larger files.
- Do not claim JMD, ZOS, or truth-authority semantics from this skill.
- If NotebookLM returns `No summary available`, treat that as a notebook state, not a failure.
- If a source is `preparing`, wait or re-query before calling it failed.
- If an ask or broad notebook query runs for around 30 seconds, continue
  waiting unless you see a real error condition.

## Quick Uses

- Create a new notebook from a bounded pack
- Add a second-wave project pack into an existing notebook
- Remove or inspect failed sources with direct NotebookLM queries
- Check whether a populated notebook is ready enough for downstream use

- default ask path prefers a visible notebook-history conversation when `--new` is not set, to maximize website/history persistence
