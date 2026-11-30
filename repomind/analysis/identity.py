"""Stable issue fingerprints and per-audit finding occurrence identities."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from pathlib import PurePosixPath
from typing import Any

SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


def _value(finding: Any, key: str, default: Any = "") -> Any:
    if isinstance(finding, dict):
        return finding.get(key, default)
    return getattr(finding, key, default)


def normalize_finding_path(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        return ""
    path = value.strip().replace("\\", "/")
    path = path.removeprefix("/workspace/")
    path = path.removeprefix("./")
    pure = PurePosixPath(path)
    if pure.is_absolute() or any(part in {"", ".", ".."} for part in pure.parts):
        return ""
    return pure.as_posix()


def _normalize_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def finding_fingerprint(finding: Any, *, repository_id: str) -> str:
    """Create a cross-job issue key; omit job, commit, artifact hash, severity and line number."""
    normalized_path = normalize_finding_path(_value(finding, "file_path"))
    tool_id = _normalize_text(_value(finding, "tool_id"))
    rule_id = _normalize_text(_value(finding, "rule_id"))
    title = _normalize_text(_value(finding, "title"))
    description = _normalize_text(_value(finding, "description"))
    category = _normalize_text(_value(finding, "category"))
    if not (
        repository_id.strip()
        and normalized_path
        and tool_id
        and rule_id
        and title
        and description
    ):
        return ""
    identity = {
        "repository_id": repository_id.strip().casefold(),
        "tool_id": tool_id,
        "rule_id": rule_id,
        "file_path": normalized_path,
        "category": category,
        "title": title,
        "description": description,
    }
    encoded = json.dumps(
        identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def finding_instance_id(
    finding: Any,
    *,
    fingerprint: str,
    execution_id: str,
    source_artifact_sha256: str = "",
) -> str:
    """Create an occurrence ID unique to one execution while stable on replay."""
    if not SHA256_RE.fullmatch(fingerprint):
        return ""
    job_id = str(_value(finding, "job_id", ""))
    if not job_id or not execution_id:
        return ""
    location = {
        "file_path": normalize_finding_path(_value(finding, "file_path")),
        "line_start": _value(finding, "line_start"),
        "line_end": _value(finding, "line_end"),
    }
    identity = json.dumps(
        {
            "job_id": job_id,
            "execution_id": execution_id,
            "finding_fingerprint": fingerprint,
            "source_artifact_sha256": (
                source_artifact_sha256
                if SHA256_RE.fullmatch(source_artifact_sha256)
                else ""
            ),
            **location,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"fi_{hashlib.sha256(identity).hexdigest()[:32]}"
