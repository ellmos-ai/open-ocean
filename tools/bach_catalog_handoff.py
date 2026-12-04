"""Capture the selected Ocean module catalog for the isolated BACH runtime."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


class CatalogHandoffError(ValueError):
    """The selected catalog cannot be safely captured for BACH."""


_PUBLIC_TEXT_FIELDS = (
    "display_name", "description", "version", "category", "status", "visibility", "commit_sha",
)
_PUBLIC_STRING_LIST_FIELDS = ("provides", "requires", "optional", "repo_aliases")


def capture_selected_catalog(path: Path) -> tuple[bytes, dict[str, Any], str]:
    """Read one stable regular-file snapshot and validate Ocean's module catalog shape."""
    path = Path(path)
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise CatalogHandoffError("selected modules catalog is not a regular file")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise CatalogHandoffError("selected modules catalog changed file type while opening")
            raw = stream.read()
            after = os.fstat(stream.fileno())
    except OSError as exc:
        raise CatalogHandoffError("selected modules catalog could not be read") from exc
    def identity(info: os.stat_result) -> tuple[int, int, int, int]:
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    if identity(before) != identity(opened) or identity(opened) != identity(after) or len(raw) != after.st_size:
        raise CatalogHandoffError("selected modules catalog changed while being captured")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CatalogHandoffError("selected modules catalog is not valid UTF-8 JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("modules"), list):
        raise CatalogHandoffError("selected modules catalog has no modules array")
    return raw, data, hashlib.sha256(raw).hexdigest()


def transaction_catalog_bytes(data: dict[str, Any], selected_path: Path) -> bytes:
    """Preserve resolver semantics while staging a captured catalog elsewhere.

    ``resolve_module`` resolves ``resolved_source`` relative to the catalog's
    parent. The transaction copy rewrites only relative resolved_source values
    to the exact path expression that the resolver would have used at the
    selected catalog location. All other catalog values remain unchanged.
    """
    result = copy.deepcopy(data)
    original_parent = Path(selected_path).parent
    for entry in result["modules"]:
        if not isinstance(entry, dict):
            continue
        source = entry.get("resolved_source")
        if source is None or source == "":
            continue
        if not isinstance(source, str):
            raise CatalogHandoffError("module resolved_source must be a path string")
        source_path = Path(source)
        if not source_path.is_absolute():
            entry["resolved_source"] = str(original_parent / source_path)
    return (json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def public_catalog_snapshot(data: dict[str, Any], source_sha256: str) -> dict[str, Any]:
    """Return a minimal BACH-readable projection of declared public rows only."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in data["modules"]:
        if not isinstance(entry, dict) or entry.get("visibility") != "public":
            continue
        module_id = entry.get("id")
        if not isinstance(module_id, str) or not module_id.strip():
            raise CatalogHandoffError("public module row has no valid id")
        if module_id in seen:
            raise CatalogHandoffError("selected public catalog contains duplicate module IDs")
        seen.add(module_id)
        source_of_truth = entry.get("source_of_truth")
        if source_of_truth is not None and not isinstance(source_of_truth, dict):
            raise CatalogHandoffError(f"public module {module_id!r} has an invalid source_of_truth object")
        repository = source_of_truth.get("repository") if isinstance(source_of_truth, dict) else None
        if repository is not None and not isinstance(repository, str):
            raise CatalogHandoffError(f"public module {module_id!r} has an invalid repository value")
        row: dict[str, Any] = {"id": module_id}
        for key in _PUBLIC_TEXT_FIELDS:
            value = entry.get(key)
            if key in entry and (value is None or isinstance(value, (str, int, float, bool))):
                row[key] = value
        for key in _PUBLIC_STRING_LIST_FIELDS:
            value = entry.get(key)
            if isinstance(value, list) and all(isinstance(item, str) for item in value):
                row[key] = list(value)
        if isinstance(repository, str) and repository and _safe_public_repository(repository):
            row["source_of_truth"] = {"repository": repository}
        # A local mirror or userinfo-bearing URL is an execution detail, not public catalog data.
        rows.append(row)
    return {
        "schema": "ocean.bach-public-module-catalog.v1",
        "source_catalog_sha256": source_sha256,
        "modules": rows,
    }


def _safe_public_repository(repository: str) -> bool:
    try:
        parsed = urlsplit(repository)
    except ValueError:
        return False
    if parsed.scheme.casefold() == "file" or not parsed.netloc:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    if parsed.query or parsed.fragment:
        return False
    return parsed.scheme.casefold() in {"http", "https", "ssh", "git", "git+https"}
