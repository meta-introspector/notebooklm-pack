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
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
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


def resolve_notebooklm_cli(explicit_path: str | None = None) -> str:
    if explicit_path:
        path = Path(explicit_path).expanduser().resolve()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    env_path = os.environ.get("NOTEBOOKLM_CLI")
    if env_path:
        path = Path(env_path).expanduser().resolve()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    for candidate in ("nlm", "notebooklm"):
        on_path = shutil.which(candidate)
        if on_path:
            return on_path
    raise RuntimeError(
        "NotebookLM CLI not found; install 'nlm' (from notebooklm-mcp-cli) or provide "
        "--notebooklm-cli /path/to/executable"
    )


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


@dataclass
class NotebookContextPlan:
    notebook_id: str | None
    notebook_title: str | None
    create_if_missing: bool


def normalize_manifest(
    manifest_path: Path,
    *,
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
            "source_count": payload.get("sources", len(normalized_sources)),
            "max_words_per_source": max_words_per_source,
            "max_bytes_per_source": max_bytes_per_source,
        },
        "packed_sources": normalized_sources,
    }


def run_json_command(cmd: list[str]) -> dict[str, Any]:
    result = subprocess.run(cmd, text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


def run_command(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, check=True)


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
    source_title = extract_required_match(r"Added source:\s*(.+?)(?:\s+\(ready\))?\s*$", result.stdout, field="source title")
    return {"source_id": source_id, "source_record": {"title": source_title}}


def execute_manifest_ingest(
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

    links: list[dict[str, Any]] = []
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
                "note": "notebooklm-mcp-cli does not expose a general 'status --json' command",
            }
        ),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Upload a notebooklm-pack manifest to NotebookLM.")
    parser.add_argument("--manifest", type=Path, required=True, help="Path to notebooklm-pack manifest.json")
    parser.add_argument("--notebook-id", default=None, help="Existing NotebookLM notebook id")
    parser.add_argument("--notebook-url", default=None, help="Existing NotebookLM notebook URL")
    parser.add_argument("--notebook-title", default=None, help="Notebook title if creating")
    parser.add_argument("--wait-timeout", type=int, default=300, help="Per-source wait timeout in seconds")
    parser.add_argument("--upload-concurrency", type=int, default=1, help="Concurrent source add/wait workers")
    parser.add_argument("--notebooklm-cli", default=None, help="Path to notebooklm CLI binary")
    parser.add_argument("--output", type=Path, required=True, help="Output JSON path")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    notebook_ref = resolve_notebook_ref(args.notebook_id, args.notebook_url)
    normalized = normalize_manifest(args.manifest.resolve())
    normalized["pack_run"]["upload_concurrency"] = args.upload_concurrency

    notebook_context = NotebookContextPlan(
        notebook_id=notebook_ref,
        notebook_title=args.notebook_title,
        create_if_missing=notebook_ref is None,
    )
    output = {
        **normalized,
        "mode": "execute",
        "execution": execute_manifest_ingest(
            normalized,
            notebook_context=notebook_context,
            wait_timeout=args.wait_timeout,
            upload_concurrency=args.upload_concurrency,
            notebooklm_cli=args.notebooklm_cli,
        ),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
