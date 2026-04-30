#!/usr/bin/env python3
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tempfile
from urllib.parse import urlparse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


DEFAULT_NOTEBOOKLM_MAX_WORDS = 500_000
DEFAULT_NOTEBOOKLM_MAX_BYTES = 200 * 1024 * 1024


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def build_pack_run_id() -> str:
    return f"notebooklm-pack-run:{uuid4()}"


def resolve_notebook_ref(notebook_id: str | None = None, notebook_url: str | None = None) -> str | None:
    if notebook_id:
        return notebook_id
    if notebook_url:
        parsed = urlparse(notebook_url)
        path = parsed.path.rstrip("/")
        prefix = "/notebook/"
        if not path.startswith(prefix):
            raise ValueError(f"unsupported NotebookLM URL: {notebook_url}")
        notebook_ref = path[len(prefix):]
        if not notebook_ref:
            raise ValueError(f"missing notebook id in URL: {notebook_url}")
        return notebook_ref
    return None


def cwd_candidates() -> list[Path]:
    cwd = Path.cwd().resolve()
    return [
        cwd,
        cwd.parent,
    ]


def resolve_notebooklm_pack_repo(explicit_path: str | None = None) -> Path:
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    env_path = os.environ.get("NOTEBOOKLM_PACK_REPO")
    if env_path:
        candidates.append(Path(env_path))
    for base in cwd_candidates():
        candidates.append(base / "notebooklm-pack")
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        if (resolved / "Cargo.toml").is_file():
            return resolved
    raise RuntimeError("notebooklm-pack repo not found; pass --notebooklm-pack-repo or set NOTEBOOKLM_PACK_REPO")


def resolve_notebooklm_cli(explicit_path: str | None = None) -> str:
    candidates: list[Path] = []
    if explicit_path:
        candidates.append(Path(explicit_path))
    env_path = os.environ.get("NOTEBOOKLM_CLI")
    if env_path:
        candidates.append(Path(env_path))
    for base in cwd_candidates():
        candidates.extend(
            [
                base / ".venv" / "bin" / "nlm",
                base / ".venv" / "bin" / "notebooklm",
                base / "notebooklm-py" / ".venv" / "bin" / "nlm",
                base / "notebooklm-py" / ".venv" / "bin" / "notebooklm",
            ]
        )
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        if resolved.is_file() and os.access(resolved, os.X_OK):
            return str(resolved)
    for candidate in ("nlm", "notebooklm"):
        on_path = shutil.which(candidate)
        if on_path:
            return on_path
    raise RuntimeError("NotebookLM CLI not found; install 'nlm' or pass --notebooklm-cli /path/to/executable")


def detect_cli_flavor(notebooklm_bin: str) -> str:
    return "nlm" if Path(notebooklm_bin).name == "nlm" else "legacy"


def load_manifest(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("manifest must be a JSON object")
    if "manifest" not in payload or not isinstance(payload["manifest"], list):
        raise ValueError("manifest payload must include a 'manifest' list")
    return payload


def require_int_field(entry: dict[str, Any], field: str, source_file: str) -> int:
    value = entry.get(field)
    if not isinstance(value, int):
        raise ValueError(f"manifest entry for {source_file!r} must include integer '{field}'")
    return value


def run_notebooklm_pack(
    notebooklm_pack_repo: Path,
    repo_input: Path,
    output_dir: Path,
    max_sources: int,
) -> subprocess.CompletedProcess[str]:
    cargo = shutil.which("cargo")
    if cargo is None:
        raise RuntimeError("cargo is required to run notebooklm-pack")
    cmd = [
        cargo,
        "run",
        "--quiet",
        "--",
        str(repo_input),
        str(output_dir),
        "--max-sources",
        str(max_sources),
    ]
    return subprocess.run(
        cmd,
        cwd=notebooklm_pack_repo,
        text=True,
        capture_output=True,
        check=True,
    )


@dataclass
class NotebookContextPlan:
    notebook_id: str | None
    notebook_title: str | None
    create_if_missing: bool


def normalize_manifest(
    manifest_path: Path,
    *,
    input_mode: str | None,
    input_ref: str | None,
    repo_scan_root: str | None,
    max_sources: int | None,
    max_words_per_source: int = DEFAULT_NOTEBOOKLM_MAX_WORDS,
    max_bytes_per_source: int = DEFAULT_NOTEBOOKLM_MAX_BYTES,
    pack_run_id: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    payload = load_manifest(manifest_path)
    source_dir = manifest_path.parent
    run_id = pack_run_id or build_pack_run_id()
    created = created_at or utc_now_iso()

    normalized_sources: list[dict[str, Any]] = []
    for index, entry in enumerate(payload["manifest"], start=1):
        source_file = source_dir / entry["file"]
        words = require_int_field(entry, "words", entry["file"])
        source_bytes = require_int_field(entry, "bytes", entry["file"])
        if words > max_words_per_source:
            raise ValueError(
                f"packed source {entry['file']!r} exceeds NotebookLM word limit: "
                f"{words} > {max_words_per_source}"
            )
        if source_bytes > max_bytes_per_source:
            raise ValueError(
                f"packed source {entry['file']!r} exceeds NotebookLM byte limit: "
                f"{source_bytes} > {max_bytes_per_source}"
            )
        normalized_sources.append(
            {
                "source_index": index,
                "source_file": entry["file"],
                "source_path": str(source_file.resolve()),
                "source_file_hash": compute_sha256(source_file),
                "repos": list(entry.get("repos", [])),
                "words": words,
                "bytes": source_bytes,
            }
        )

    return {
        "pack_run": {
            "pack_run_id": run_id,
            "created_at": created,
            "manifest_path": str(manifest_path.resolve()),
            "input_mode": input_mode,
            "input_ref": input_ref,
            "repo_scan_root": repo_scan_root,
            "max_sources": max_sources,
            "source_count": payload.get("sources", len(normalized_sources)),
            "max_words_per_source": max_words_per_source,
            "max_bytes_per_source": max_bytes_per_source,
        },
        "packed_sources": normalized_sources,
    }


def build_command_plan(
    normalized: dict[str, Any],
    *,
    notebook_context: NotebookContextPlan,
    wait_timeout: int,
) -> list[dict[str, Any]]:
    plan: list[dict[str, Any]] = []
    notebook_ref = notebook_context.notebook_id or "__NOTEBOOK_ID__"

    if notebook_context.create_if_missing:
        title = notebook_context.notebook_title or "NotebookLM Pack Import"
        plan.append(
            {
                "step": "create_notebook",
                "command": ["nlm", "create", "notebook", title],
                "notebook_ref": "__NOTEBOOK_ID__",
            }
        )

    for source in normalized["packed_sources"]:
        plan.append(
            {
                "step": "add_source",
                "source_file": source["source_file"],
                "source_file_hash": source["source_file_hash"],
                "command": [
                    "nlm",
                    "source",
                    "add",
                    notebook_ref,
                    "--file",
                    source["source_path"],
                    "--wait",
                    "--wait-timeout",
                    str(wait_timeout),
                ],
                "notebook_ref": notebook_ref,
            }
        )

    plan.extend(
        [
            {
                "step": "list_sources",
                "command": ["nlm", "list", "sources", notebook_ref, "--json"],
                "notebook_ref": notebook_ref,
            },
            {
                "step": "list_artifacts",
                "command": ["nlm", "status", "artifacts", notebook_ref, "--json"],
                "notebook_ref": notebook_ref,
            },
            {
                "step": "status",
                "command": ["nlm", "status", "artifacts", notebook_ref, "--json"],
                "notebook_ref": notebook_ref,
            },
        ]
    )
    return plan


def run_json_command(cmd: list[str]) -> dict[str, Any]:
    result = subprocess.run(cmd, text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


def run_command(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, check=True)


def run_text_command(cmd: list[str], *, status_label: str | None = None, poll_seconds: float = 5.0) -> str:
    started = time.monotonic()
    stage_markers: tuple[tuple[str, str], ...] = (
        ("Fetching CSRF and session tokens from NotebookLM", "auth bootstrap"),
        ("Authentication tokens obtained successfully", "auth ok"),
        ("Opening NotebookLM client", "client open"),
        ("RPC GET_NOTEBOOK starting", "get_notebook start"),
        ("RPC GET_NOTEBOOK completed", "get_notebook ok"),
        ("Answer:", "answer received"),
        ("New conversation:", "conversation id returned"),
    )
    with tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8") as stdout_handle, tempfile.NamedTemporaryFile(mode="w+", encoding="utf-8") as stderr_handle:
        process = subprocess.Popen(cmd, text=True, stdout=stdout_handle, stderr=stderr_handle)
        last_reported = 0
        last_stage_summary = "none"
        while True:
            returncode = process.poll()
            stdout_handle.flush()
            stderr_handle.flush()
            stdout_handle.seek(0)
            stderr_handle.seek(0)
            stdout = stdout_handle.read()
            stderr = stderr_handle.read()
            combined = f"{stderr}\n{stdout}"
            stages_seen = [label for marker, label in stage_markers if marker in combined]
            stage_summary = ", ".join(stages_seen) if stages_seen else "none"
            if returncode is not None:
                elapsed = round(time.monotonic() - started, 2)
                if status_label:
                    print(
                        f"[notebooklm-pack-ops] {status_label} completed in {elapsed}s; stages seen: {stage_summary}",
                        file=sys.stderr,
                    )
                if returncode != 0:
                    label = status_label or 'command'
                    stderr_tail = '\n'.join((stderr or '').splitlines()[-40:])
                    stdout_tail = '\n'.join((stdout or '').splitlines()[-40:])
                    raise RuntimeError(
                        f"{label} failed after {elapsed}s with exit code {returncode}\n"
                        f"Stages seen: {stage_summary}\n"
                        f"STDERR tail:\n{stderr_tail or '<empty>'}\n"
                        f"STDOUT tail:\n{stdout_tail or '<empty>'}"
                    )
                return stdout
            elapsed = int(time.monotonic() - started)
            if stage_summary != last_stage_summary and stage_summary != 'none' and status_label:
                print(f"[notebooklm-pack-ops] {status_label} stages: {stage_summary}", file=sys.stderr)
                last_stage_summary = stage_summary
            if elapsed >= last_reported + 30:
                last_reported = elapsed
                label = status_label or 'command'
                print(
                    f"[notebooklm-pack-ops] waiting on {label} for {elapsed}s; stages seen: {stage_summary}",
                    file=sys.stderr,
                )
            time.sleep(poll_seconds)


def require_nested_id(payload: dict[str, Any], key: str) -> tuple[str, dict[str, Any]]:
    nested = payload.get(key)
    if not isinstance(nested, dict):
        raise ValueError(f"expected '{key}' object in notebooklm JSON response")
    nested_id = nested.get("id")
    if not isinstance(nested_id, str) or not nested_id:
        raise ValueError(f"expected '{key}.id' in notebooklm JSON response")
    return nested_id, nested


def extract_required_match(pattern: str, text: str, *, field: str) -> str:
    match = re.search(pattern, text, re.MULTILINE)
    if not match:
        raise ValueError(f"could not parse {field} from CLI output: {text!r}")
    return match.group(1).strip()


def create_notebook_with_nlm(notebooklm_bin: str, notebook_title: str | None) -> tuple[str, str | None]:
    requested_title = notebook_title or "NotebookLM Pack Import"
    result = run_command([notebooklm_bin, "create", "notebook", requested_title])
    notebook_id = extract_required_match(r"^\s*ID:\s*(\S+)\s*$", result.stdout, field="notebook id")
    return notebook_id, requested_title


def add_source_with_nlm(
    notebooklm_bin: str,
    *,
    notebook_id: str,
    source_path: str,
    wait_timeout: int,
) -> dict[str, Any]:
    result = run_command(
        [
            notebooklm_bin,
            "source",
            "add",
            notebook_id,
            "--file",
            source_path,
            "--wait",
            "--wait-timeout",
            str(wait_timeout),
        ]
    )
    source_id = extract_required_match(r"^\s*Source ID:\s*(\S+)\s*$", result.stdout, field="source id")
    source_title = extract_required_match(
        r"Added source:\s*(.+?)(?:\s+\(ready\))?\s*$",
        result.stdout,
        field="source title",
    )
    return {"source_id": source_id, "source_record": {"title": source_title}}


def execute_notebooklm_plan(
    normalized: dict[str, Any],
    *,
    notebook_context: NotebookContextPlan,
    wait_timeout: int,
    upload_concurrency: int,
    notebooklm_cli: str | None = None,
) -> dict[str, Any]:
    notebooklm_bin = resolve_notebooklm_cli(notebooklm_cli)
    cli_flavor = detect_cli_flavor(notebooklm_bin)

    notebook_id = notebook_context.notebook_id
    notebook_title = notebook_context.notebook_title
    if notebook_id is None:
        if cli_flavor == "legacy":
            created = run_json_command(
                [notebooklm_bin, "create", notebook_title or "NotebookLM Pack Import", "--json"]
            )
            notebook_id, notebook_record = require_nested_id(created, "notebook")
            notebook_title = notebook_record.get("title", notebook_title)
        else:
            notebook_id, notebook_title = create_notebook_with_nlm(notebooklm_bin, notebook_title)

    if upload_concurrency < 1:
        raise ValueError("upload_concurrency must be at least 1")

    links: list[dict[str, Any]] = []
    packed_sources = normalized["packed_sources"]

    def add_source(source: dict[str, Any]) -> dict[str, Any]:
        if cli_flavor == "legacy":
            added = run_json_command(
                [
                    notebooklm_bin,
                    "source",
                    "add",
                    source["source_path"],
                    "--notebook",
                    notebook_id,
                    "--json",
                ]
            )
            source_id, source_record = require_nested_id(added, "source")
        else:
            parsed = add_source_with_nlm(
                notebooklm_bin,
                notebook_id=notebook_id,
                source_path=source["source_path"],
                wait_timeout=wait_timeout,
            )
            source_id = parsed["source_id"]
            source_record = parsed["source_record"]
        return {
            "source": source,
            "source_id": source_id,
            "source_record": source_record,
        }

    def wait_for_added_source(added_record: dict[str, Any]) -> None:
        if cli_flavor != "legacy":
            return
        subprocess.run(
            [
                notebooklm_bin,
                "source",
                "wait",
                added_record["source_id"],
                "-n",
                notebook_id,
                "--timeout",
                str(wait_timeout),
            ],
            text=True,
            capture_output=True,
            check=True,
        )

    if upload_concurrency == 1:
        added_records = [add_source(source) for source in packed_sources]
        if cli_flavor == "legacy":
            for added_record in added_records:
                wait_for_added_source(added_record)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=upload_concurrency) as executor:
            added_records = list(executor.map(add_source, packed_sources))
        if cli_flavor == "legacy":
            with concurrent.futures.ThreadPoolExecutor(max_workers=upload_concurrency) as executor:
                list(executor.map(wait_for_added_source, added_records))

    for added_record in added_records:
        source = added_record["source"]
        source_record = added_record["source_record"]
        links.append(
            {
                "pack_run_id": normalized["pack_run"]["pack_run_id"],
                "source_file": source["source_file"],
                "source_file_hash": source["source_file_hash"],
                "repos": source["repos"],
                "notebook_id": notebook_id,
                "notebook_title": notebook_title,
                "notebook_source_id": added_record["source_id"],
                "notebook_source_title": source_record.get("title"),
                "captured_at": utc_now_iso(),
            }
        )

    return {
        "notebook": {"notebook_id": notebook_id, "notebook_title": notebook_title},
        "notebooklm_cli": notebooklm_bin,
        "cli_flavor": cli_flavor,
        "upload_concurrency": upload_concurrency,
        "links": links,
        "sources_state": (
            run_json_command([notebooklm_bin, "source", "list", "--notebook", notebook_id, "--json"])
            if cli_flavor == "legacy"
            else run_json_command([notebooklm_bin, "list", "sources", notebook_id, "--json"])
        ),
        "artifacts_state": (
            run_json_command([notebooklm_bin, "artifact", "list", "--notebook", notebook_id, "--json"])
            if cli_flavor == "legacy"
            else run_json_command([notebooklm_bin, "status", "artifacts", notebook_id, "--json"])
        ),
        "status_state": (
            run_json_command([notebooklm_bin, "status", "--json"])
            if cli_flavor == "legacy"
            else {
                "cli_flavor": cli_flavor,
                "note": "nlm does not expose a general status --json command; status artifacts is used instead",
            }
        ),
    }


def extract_conversation_id(output_text: str) -> str | None:
    marker = "New conversation:"
    for line in output_text.splitlines():
        if line.startswith(marker):
            value = line[len(marker):].strip()
            return value or None
    return None


def fetch_history_text(notebooklm_cli: str, notebook_id: str) -> str:
    if detect_cli_flavor(notebooklm_cli) == "nlm":
        raise RuntimeError("history query is not supported by the current 'nlm' CLI")
    history_cmd = [notebooklm_cli, "history", "--notebook", notebook_id]
    return run_text_command(history_cmd, status_label="history verification")


def verify_conversation_visible(notebooklm_cli: str, notebook_id: str, conversation_id: str) -> bool:
    history_text = fetch_history_text(notebooklm_cli, notebook_id)
    return conversation_id in history_text


def extract_visible_conversation_ids(history_text: str) -> list[str]:
    ids: list[str] = []
    for line in history_text.splitlines():
        line = line.strip()
        if '│' not in line:
            continue
        parts = [part.strip() for part in line.split('│')]
        if len(parts) < 3:
            continue
        candidate = parts[2]
        if len(candidate) == 36 and candidate.count('-') == 4:
            ids.append(candidate)
    return ids


def pick_default_conversation_id(notebooklm_cli: str, notebook_id: str) -> str | None:
    history_text = fetch_history_text(notebooklm_cli, notebook_id)
    ids = extract_visible_conversation_ids(history_text)
    return ids[0] if ids else None


def query_notebook(
    *,
    notebook_id: str,
    query_kind: str,
    source_id: str | None,
    history_limit: int | None,
    notebooklm_cli: str | None,
) -> dict[str, Any]:
    notebooklm_bin = resolve_notebooklm_cli(notebooklm_cli)
    cli_flavor = detect_cli_flavor(notebooklm_bin)
    json_kinds = {"source-list", "artifact-list", "status", "summary", "source-get", "source-guide", "source-fulltext"}
    if cli_flavor == "legacy":
        if query_kind == "source-list":
            cmd = [notebooklm_bin, "source", "list", "--notebook", notebook_id, "--json"]
        elif query_kind == "artifact-list":
            cmd = [notebooklm_bin, "artifact", "list", "--notebook", notebook_id, "--json"]
        elif query_kind == "status":
            cmd = [notebooklm_bin, "status", "--json"]
        elif query_kind == "history":
            cmd = [notebooklm_bin, "history", "--notebook", notebook_id]
            if history_limit is not None:
                cmd.extend(["--limit", str(history_limit)])
        elif query_kind == "summary":
            cmd = [notebooklm_bin, "summary", "--notebook", notebook_id]
            json_kinds.discard("summary")
        elif query_kind == "source-get":
            if source_id is None:
                raise SystemExit("--source-id is required for source-get")
            cmd = [notebooklm_bin, "source", "get", source_id, "--notebook", notebook_id, "--json"]
        elif query_kind == "source-guide":
            if source_id is None:
                raise SystemExit("--source-id is required for source-guide")
            cmd = [notebooklm_bin, "source", "guide", source_id, "--notebook", notebook_id]
            json_kinds.discard("source-guide")
        elif query_kind == "source-fulltext":
            if source_id is None:
                raise SystemExit("--source-id is required for source-fulltext")
            cmd = [notebooklm_bin, "source", "fulltext", source_id, "--notebook", notebook_id]
            json_kinds.discard("source-fulltext")
        else:
            raise SystemExit(f"unsupported query kind: {query_kind}")
    else:
        if query_kind == "source-list":
            cmd = [notebooklm_bin, "list", "sources", notebook_id, "--json"]
        elif query_kind == "artifact-list":
            cmd = [notebooklm_bin, "status", "artifacts", notebook_id, "--json"]
        elif query_kind == "status":
            cmd = [notebooklm_bin, "status", "artifacts", notebook_id, "--json"]
        elif query_kind == "history":
            raise SystemExit("query-kind history is not supported by the current 'nlm' CLI")
        elif query_kind == "summary":
            cmd = [notebooklm_bin, "notebook", "describe", notebook_id, "--json"]
        elif query_kind == "source-get":
            if source_id is None:
                raise SystemExit("--source-id is required for source-get")
            cmd = [notebooklm_bin, "source", "get", source_id, "--json"]
        elif query_kind == "source-guide":
            if source_id is None:
                raise SystemExit("--source-id is required for source-guide")
            cmd = [notebooklm_bin, "source", "describe", source_id, "--json"]
        elif query_kind == "source-fulltext":
            if source_id is None:
                raise SystemExit("--source-id is required for source-fulltext")
            cmd = [notebooklm_bin, "source", "content", source_id, "--json"]
        else:
            raise SystemExit(f"unsupported query kind: {query_kind}")

    if query_kind in json_kinds:
        return {
            "query_kind": query_kind,
            "notebook_id": notebook_id,
            "source_id": source_id,
            "cli_flavor": cli_flavor,
            "result": run_json_command(cmd),
        }
    return {
        "query_kind": query_kind,
        "notebook_id": notebook_id,
        "source_id": source_id,
        "cli_flavor": cli_flavor,
        "result_text": run_text_command(cmd, status_label="query"),
    }


def ask_notebook(
    *,
    notebook_id: str,
    question: str,
    conversation_id: str | None,
    start_new: bool,
    source_ids: list[str],
    as_json: bool,
    notebooklm_cli: str | None,
) -> dict[str, Any]:
    notebooklm_bin = resolve_notebooklm_cli(notebooklm_cli)
    cli_flavor = detect_cli_flavor(notebooklm_bin)
    effective_conversation_id = conversation_id
    if cli_flavor == "legacy" and effective_conversation_id is None and not start_new:
        effective_conversation_id = pick_default_conversation_id(notebooklm_bin, notebook_id)
        if effective_conversation_id:
            print(
                f"[notebooklm-pack-ops] defaulting to visible conversation {effective_conversation_id}",
                file=sys.stderr,
            )
    if cli_flavor == "legacy":
        cmd = [notebooklm_bin, '-vv', 'ask', question, '--notebook', notebook_id]
        if effective_conversation_id:
            cmd.extend(["--conversation-id", effective_conversation_id])
        if start_new:
            cmd.append("--new")
        for source_id in source_ids:
            cmd.extend(["--source", source_id])
        if as_json:
            cmd.append("--json")
    else:
        cmd = [notebooklm_bin, "notebook", "query", notebook_id, question]
        if effective_conversation_id:
            cmd.extend(["--conversation-id", effective_conversation_id])
        if source_ids:
            cmd.extend(["--source-ids", ",".join(source_ids)])
        if as_json:
            cmd.append("--json")
            return {
                "query_kind": "ask",
                "notebook_id": notebook_id,
                "question": question,
                "conversation_id": effective_conversation_id,
                "cli_flavor": cli_flavor,
                "result": run_json_command(cmd),
            }
    result_text = run_text_command(cmd, status_label="ask")
    conversation_ref = extract_conversation_id(result_text)
    history_visible = None
    if cli_flavor == "legacy" and conversation_ref:
        history_visible = verify_conversation_visible(notebooklm_bin, notebook_id, conversation_ref)
        if not history_visible:
            print(
                f"[notebooklm-pack-ops] warning: conversation id {conversation_ref} not visible in history after ask",
                file=sys.stderr,
            )
    return {
        "query_kind": "ask",
        "notebook_id": notebook_id,
        "question": question,
        "cli_flavor": cli_flavor,
        "requested_conversation_id": effective_conversation_id,
        "conversation_id": conversation_ref,
        "history_visible": history_visible,
        "result_text": result_text,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run notebooklm-pack plus NotebookLM ingest/query operations from any repo.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    pack = subparsers.add_parser("pack-ingest", help="Normalize or run notebooklm-pack, then optionally ingest")
    pack.add_argument("--manifest", type=Path, default=None, help="Path to notebooklm-pack manifest.json")
    pack.add_argument("--run-pack", action="store_true", help="Run notebooklm-pack before normalization")
    pack.add_argument("--notebooklm-pack-repo", default=None, help="Path to notebooklm-pack repo")
    pack.add_argument("--repo-input", type=Path, default=None, help="Repo list file or scan root for notebooklm-pack")
    pack.add_argument("--pack-output-dir", type=Path, default=None, help="Output dir for notebooklm-pack")
    pack.add_argument("--max-sources", type=int, default=50, help="Max sources for notebooklm-pack")
    pack.add_argument("--input-mode", choices=["repo_list", "scan_root"], default=None)
    pack.add_argument("--input-ref", default=None, help="Operator-friendly input reference label")
    pack.add_argument("--repo-scan-root", default=None, help="Original repo scan root")
    pack.add_argument("--max-words-per-source", type=int, default=DEFAULT_NOTEBOOKLM_MAX_WORDS)
    pack.add_argument("--max-bytes-per-source", type=int, default=DEFAULT_NOTEBOOKLM_MAX_BYTES)
    pack.add_argument("--notebook-id", default=None, help="Existing NotebookLM notebook id")
    pack.add_argument("--notebook-url", default=None, help="Existing NotebookLM notebook URL")
    pack.add_argument("--notebook-title", default=None, help="Notebook title if creating")
    pack.add_argument("--execute", action="store_true", help="Run live NotebookLM operations")
    pack.add_argument("--wait-timeout", type=int, default=300)
    pack.add_argument("--upload-concurrency", type=int, default=1, help="Concurrent source add/wait workers for live ingest")
    pack.add_argument("--notebooklm-cli", default=None, help="Path to notebooklm CLI binary")
    pack.add_argument("--output", type=Path, required=True, help="Output JSON path")

    query = subparsers.add_parser("query", help="Query notebook or source state")
    query.add_argument("--notebook-id", default=None, help="Notebook id to query")
    query.add_argument("--notebook-url", default=None, help="Notebook URL to query")
    query.add_argument(
        "--query-kind",
        required=True,
        choices=["source-list", "artifact-list", "status", "summary", "history", "source-get", "source-guide", "source-fulltext"],
        help="NotebookLM query to run",
    )
    query.add_argument("--source-id", default=None, help="Source id for source-specific queries")
    query.add_argument("--history-limit", type=int, default=None, help="Optional history limit for query-kind history")
    query.add_argument("--notebooklm-cli", default=None, help="Path to notebooklm CLI binary")
    query.add_argument("--output", type=Path, default=None, help="Optional output path")

    ask = subparsers.add_parser("ask", help="Ask NotebookLM a question")
    ask.add_argument("--notebook-id", default=None, help="Notebook id to query")
    ask.add_argument("--notebook-url", default=None, help="Notebook URL to query")
    ask.add_argument("--question", required=True, help="Question to ask NotebookLM")
    ask.add_argument("--conversation-id", default=None, help="Continue a specific conversation")
    ask.add_argument("--new", action="store_true", help="Start a new conversation")
    ask.add_argument("--source-id", action="append", default=[], help="Restrict the question to a source id; repeatable")
    ask.add_argument("--json", action="store_true", help="Return structured JSON answer")
    ask.add_argument("--notebooklm-cli", default=None, help="Path to notebooklm CLI binary")
    ask.add_argument("--output", type=Path, default=None, help="Optional output path")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv or sys.argv[1:])

    if args.command == "pack-ingest":
        notebook_ref = resolve_notebook_ref(args.notebook_id, args.notebook_url)
        manifest_path = args.manifest
        pack_run_stdout: str | None = None
        if args.run_pack:
            if args.repo_input is None or args.pack_output_dir is None:
                raise SystemExit("--run-pack requires --repo-input and --pack-output-dir")
            args.pack_output_dir.mkdir(parents=True, exist_ok=True)
            result = run_notebooklm_pack(
                resolve_notebooklm_pack_repo(args.notebooklm_pack_repo),
                args.repo_input.resolve(),
                args.pack_output_dir.resolve(),
                args.max_sources,
            )
            pack_run_stdout = result.stdout
            manifest_path = args.pack_output_dir / "manifest.json"

        if manifest_path is None:
            raise SystemExit("either --manifest or --run-pack must be supplied")

        normalized = normalize_manifest(
            manifest_path.resolve(),
            input_mode=args.input_mode,
            input_ref=args.input_ref or (str(args.repo_input.resolve()) if args.repo_input else None),
            repo_scan_root=args.repo_scan_root,
            max_sources=args.max_sources,
            max_words_per_source=args.max_words_per_source,
            max_bytes_per_source=args.max_bytes_per_source,
        )

        notebook_context = NotebookContextPlan(
            notebook_id=notebook_ref,
            notebook_title=args.notebook_title,
            create_if_missing=notebook_ref is None,
        )
        output: dict[str, Any] = {
            **normalized,
            "mode": "execute" if args.execute else "dry_run",
            "command_plan": build_command_plan(
                normalized,
                notebook_context=notebook_context,
                wait_timeout=args.wait_timeout,
            ),
        }
        output["pack_run"]["upload_concurrency"] = args.upload_concurrency
        if pack_run_stdout is not None:
            output["pack_run"]["pack_stdout"] = pack_run_stdout
        if args.execute:
            output["execution"] = execute_notebooklm_plan(
                normalized,
                notebook_context=notebook_context,
                wait_timeout=args.wait_timeout,
                upload_concurrency=args.upload_concurrency,
                notebooklm_cli=args.notebooklm_cli,
            )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
        return 0

    if args.command == "query":
        notebook_ref = resolve_notebook_ref(args.notebook_id, args.notebook_url)
        if notebook_ref is None:
            raise SystemExit("either --notebook-id or --notebook-url is required")
        output = query_notebook(
            notebook_id=notebook_ref,
            query_kind=args.query_kind,
            source_id=args.source_id,
            history_limit=args.history_limit,
            notebooklm_cli=args.notebooklm_cli,
        )
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
        else:
            if "result_text" in output:
                sys.stdout.write(output["result_text"])
            else:
                sys.stdout.write(json.dumps(output, indent=2) + "\n")
        return 0

    if args.command == "ask":
        notebook_ref = resolve_notebook_ref(args.notebook_id, args.notebook_url)
        if notebook_ref is None:
            raise SystemExit("either --notebook-id or --notebook-url is required")
        output = ask_notebook(
            notebook_id=notebook_ref,
            question=args.question,
            conversation_id=args.conversation_id,
            start_new=args.new,
            source_ids=args.source_id,
            as_json=args.json,
            notebooklm_cli=args.notebooklm_cli,
        )
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
        else:
            if "result_text" in output:
                sys.stdout.write(output["result_text"])
            else:
                sys.stdout.write(json.dumps(output, indent=2) + "\n")
        return 0

    raise SystemExit(f"unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
