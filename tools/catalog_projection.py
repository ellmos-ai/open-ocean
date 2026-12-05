"""Read-only catalog projection ``bach.catalog.v1`` over OCEAN's own composition.

Same contract as BACH ``GET /api/capabilities/catalog`` (item, source and envelope fields are
unchanged; no second contract). The data comes only from the OCEAN workspace: ``ocean.install.json``
(components, fetch, activate, bundle verification), ``modules/<id>`` and ``skills/<name>/SKILL.md``.
Nothing is written, nothing is mocked: a missing or broken source is ``availability: missing|error``
with empty items, one broken source never stops the others, counts are derived from the items and
every output string is path-redacted (``<pfad>``). ``satellite`` has no OCEAN source and stays missing.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tools.install_binding import installation_binding, runtime_binding_matches

SCHEMA = "bach.catalog.v1"
KINDS = ("module", "bundle", "stack", "skill", "satellite")
MAX_ITEMS = 5000
MAX_BYTES = 32 * 1024 * 1024
SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
REDACTED = "<pfad>"
INSTALL_STATE = "ocean.install.json"
RUNTIME_STATE = "ocean.runtime.json"

_TAIL = r"[^\s\"'<>|,;)]*"
_PATH_PATTERNS = [
    re.compile(r"file://[^\s\"'<>|,;)]+"),
    re.compile(r"(?<!\w)[A-Za-z]:[\\/]" + _TAIL),
    re.compile(r"\\\\[^\s\"'<>|,;)]+"),
    re.compile(r"(?<!\w)~[\\/]" + _TAIL),
    re.compile(r"%[A-Za-z_]+%[\\/]" + _TAIL),
    re.compile(r"(?<![^\s\"'(=\[:,;])/(?!api/)[^\s/\"'<>|,;)]+/[^\s\"'<>|,;)]+"),
]
_REPARSE_FLAG = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _text(value: Any, limit: int = 500) -> str | None:
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _strings(value: Any) -> list[str]:
    return [x for x in _list(value) if isinstance(x, str)]


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _time(raw: Any) -> tuple[str | None, str, str | None]:
    """(utc_iso | None, basis, raw_when_not_normalised); a zone-less time is never shown as UTC."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, "absent", None
    if not isinstance(raw, str):
        return None, "unparsable", None
    candidate = raw.strip()
    try:
        parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        return None, "unparsable", candidate[:80]
    if parsed.tzinfo is None:
        return None, "no_timezone", candidate[:80]
    return parsed.astimezone(timezone.utc).isoformat(), "declared", None


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attributes = getattr(os.lstat(path), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attributes & _REPARSE_FLAG)


def _child(root: Path, *segments: str) -> Path | None:
    """A path below ``root`` made of safe segments, none of them a link (pre-filter, then re-checked on read)."""
    path = root
    for segment in segments:
        if not SAFE_SEGMENT.fullmatch(segment) or segment in {".", ".."}:
            return None
        path = path / segment
        if _is_link(path):
            return None
    return path


def _final_path(fd: int) -> str | None:
    """Final (link-resolved) path of an open file descriptor, or None when the platform cannot tell."""
    try:
        if sys.platform == "win32":
            import ctypes
            import msvcrt
            from ctypes import wintypes
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
            kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
            handle = msvcrt.get_osfhandle(fd)
            size = 1024
            buffer = ctypes.create_unicode_buffer(size)
            length = kernel32.GetFinalPathNameByHandleW(handle, buffer, size, 0)
            if length >= size:
                size = length + 1
                buffer = ctypes.create_unicode_buffer(size)
                length = kernel32.GetFinalPathNameByHandleW(handle, buffer, size, 0)
            if length == 0 or length >= size:
                return None
            path = buffer.value
            if path.startswith("\\\\?\\UNC\\"):
                return "\\\\" + path[8:]
            return path[4:] if path.startswith("\\\\?\\") else path
        if sys.platform == "darwin":
            import fcntl
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
            return os.fsdecode(raw.split(b"\0", 1)[0]) or None
        if sys.platform.startswith("linux"):
            return os.readlink(f"/proc/self/fd/{fd}")
    except (OSError, ImportError, AttributeError, ValueError):
        return None
    return None


def _inside(path: str, root: Path) -> bool:
    candidate = os.path.normcase(os.path.realpath(path))
    base = os.path.normcase(os.path.realpath(root))
    return candidate == base or candidate.startswith(base.rstrip(os.sep) + os.sep)


def _open_inside(path: Path, root: Path) -> int:
    """Open read-only, then verify the final path of THIS handle lies inside the root (no check-then-open gap).
    A platform that cannot report the final path fails closed."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        final = _final_path(fd)
        if final is None:
            raise PermissionError("final_path_unavailable")
        if not _inside(final, root):
            raise PermissionError("outside_root")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _read_bytes(path: Path, root: Path, limit: int = MAX_BYTES) -> tuple[bytes, str]:
    """Read a regular file through a handle whose final path is verified inside ``root``; (bytes, mtime_iso)."""
    if _is_link(path):
        raise PermissionError("link")
    with os.fdopen(_open_inside(path, root), "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError("missing")
        raw = handle.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("too_large")
    return raw, _iso(info.st_mtime)


class _Source:
    """One source record; a failure becomes availability, never an exception."""

    def __init__(self, source_id: str, kind: str, label: str):
        self.record = {"id": source_id, "kind": kind, "path_label": label, "host": None, "schema": None,
                       "source_version": None, "generated_at": None, "generated_at_basis": "absent",
                       "generated_at_raw": None, "modified_at": None, "availability": "missing", "error": None}

    def fail(self, reason: str) -> None:
        self.record.update(availability="error", error=reason)

    def mark_available(self, version: str | None, mtime: str | None, schema: str | None = None,
                       generated: Any = None) -> None:
        stamp, basis, raw = _time(generated)
        self.record.update(availability="available", source_version=version, error=None, modified_at=mtime,
                           schema=schema, generated_at=stamp, generated_at_basis=basis, generated_at_raw=raw)
        if basis == "absent":
            self.record.update(generated_at=mtime, generated_at_basis="file_mtime")


def _measured() -> dict:
    return {"installed": None, "runtime_active": None, "connection_state": "unverified",
            "observed_at": None, "host": None, "evidence": None}


def _unknown_git() -> dict:
    return {"state": "unknown", "branch": None, "last_commit": None, "last_commit_raw": None, "observed_at": None,
            "observed_at_basis": "absent", "observed_at_raw": None, "host": None, "source": None}


def _item(item_id: str, item_type: str, name: str, source_id: str, **extra: Any) -> dict:
    base = {"id": item_id, "type": item_type, "aliases": [], "name": name, "description": None, "version": None,
            "category": None, "status": None, "visibility": None, "repository": None,
            "pin": {"commit": None, "content_hash": None, "source_version": None, "verified": None},
            "provides": [], "requires": [], "optional": [], "relations": [], "measured": _measured(),
            "git": _unknown_git(), "git_hosts": [], "source_ids": [source_id]}
    base.update(extra)
    return base


def _requirement(value: Any) -> str | None:
    return value if value in ("required", "recommended", "optional") else None


def _redact(node: Any, counter: list[int]) -> Any:
    if isinstance(node, str):
        for pattern in _PATH_PATTERNS:
            node, n = pattern.subn(REDACTED, node)
            counter[0] += n
        return node
    if isinstance(node, list):
        return [_redact(x, counter) for x in node]
    if isinstance(node, dict):
        return {k: _redact(v, counter) for k, v in node.items()}
    return node


def _load_install_snapshot(workspace: Path, sources: list[dict]) -> tuple[dict, dict, dict, bytes]:
    """Read the installer receipt once and return its projection and exact byte snapshot."""
    src = _Source("ocean_install_state", "composition", "<workspace>/" + INSTALL_STATE)
    sources.append(src.record)
    path = _child(workspace, INSTALL_STATE)
    if path is None:
        src.fail("unsafe_path")
        return {}, {}, {}, b""
    try:
        raw, mtime = _read_bytes(path, workspace)
        data = json.loads(raw.decode("utf-8-sig"))
    except FileNotFoundError:
        src.record["error"] = "file_missing"
        return {}, {}, {}, b""
    except (OSError, ValueError, UnicodeError) as exc:
        src.fail(type(exc).__name__)
        return {}, {}, {}, b""
    plan = _dict(_dict(data).get("plan"))
    transaction = _dict(plan.get("transaction"))
    if _dict(data).get("schema") != "ellmos.open-ocean-install-state.v1" or not isinstance(transaction.get("components"), list):
        src.fail("install_state_unsupported")
        return {}, {}, {}, b""
    src.mark_available(hashlib.sha256(raw).hexdigest(), mtime, _text(data.get("schema"), 120), data.get("recorded_at"))
    return transaction, plan, _dict(data), raw


def _load_install(workspace: Path, sources: list[dict]) -> tuple[dict, dict]:
    """Compatibility wrapper returning only (transaction, plan)."""
    transaction, plan, _install, _raw = _load_install_snapshot(workspace, sources)
    return transaction, plan


def _bound_install(workspace: Path, install: dict, raw: bytes) -> dict | None:
    """Validate the already-read receipt snapshot; do not reread a mutable path."""
    return installation_binding(install, raw, workspace)


def module_state(
    workspace: Path,
    module_id: str,
    component: dict,
    fetched: dict,
    install_binding: dict | None,
) -> tuple[bool | None, str]:
    """Measure only modules tied to the current host/generation and installer pin."""
    if install_binding is None:
        return None, "install_receipt_unbound"
    modules_dir = _child(workspace, "modules")
    if modules_dir is None:
        return None, "bound_install_receipt+module_path_unsafe"
    try:
        modules_stat = modules_dir.lstat()
    except FileNotFoundError:
        return False, "bound_install_receipt+directory_absent"
    except OSError:
        return None, "bound_install_receipt+module_path_unreadable"
    if _is_link(modules_dir) or not stat.S_ISDIR(modules_stat.st_mode):
        return None, "bound_install_receipt+module_path_not_directory"
    if not SAFE_SEGMENT.fullmatch(module_id) or module_id in {".", ".."}:
        return None, "bound_install_receipt+module_path_unsafe"
    directory = modules_dir / module_id
    if _is_link(directory):
        return None, "bound_install_receipt+module_path_unsafe"
    try:
        directory_stat = directory.lstat()
    except FileNotFoundError:
        return False, "bound_install_receipt+directory_absent"
    except OSError:
        return None, "bound_install_receipt+module_path_unreadable"
    if not stat.S_ISDIR(directory_stat.st_mode):
        return None, "bound_install_receipt+module_path_not_directory"
    if component.get("status") != "resolved":
        return None, "bound_install_receipt+component_unresolved"
    detail = _dict(component.get("detail"))
    binding = _dict(detail.get("binding"))
    expected = _text(_dict(fetched.get("detail")).get("sha") or binding.get("commit"), 80)
    if not expected or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", expected):
        return None, "bound_install_receipt+pin_missing"
    if module_id == "ellmos-system-gui":
        archive_sha = _text(detail.get("archive_sha256"), 64)
        if not archive_sha or not re.fullmatch(r"[0-9a-fA-F]{64}", archive_sha):
            return None, "bound_install_receipt+gui_pin_missing"
        try:
            from tools.gui_consumer import verify_installed_gui
            verified = verify_installed_gui(
                directory,
                source_commit=expected,
                archive_sha256=archive_sha,
            )
        except (ImportError, OSError, ValueError, TypeError):
            return None, "bound_install_receipt+gui_release_unverified"
        if not verified.installed_verified:
            return None, "bound_install_receipt+gui_release_unverified"
        return True, "bound_install_receipt+host_generation+verified_gui_release"
    git_dir = _child(workspace, "modules", module_id, ".git")
    if git_dir is None or not (git_dir.is_dir() or git_dir.is_file()):
        return None, "bound_install_receipt+module_identity_missing"
    # Git repository-selection/config overrides can make `git -C directory`
    # report HEAD from an unrelated repository while its worktree path looks
    # correct. Start with no inherited GIT_* variables and allow only these
    # harmless, explicitly controlled read-only settings.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update({
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    })
    try:
        root_result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=5, env=env, check=False,
        )
        if root_result.returncode != 0 or Path(root_result.stdout.strip()).resolve() != directory.resolve():
            return None, "bound_install_receipt+module_identity_unreadable"
        result = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "--verify", "HEAD"],
            capture_output=True, text=True, timeout=5, env=env, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None, "bound_install_receipt+module_identity_unreadable"
    actual = result.stdout.strip()
    if result.returncode != 0 or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", actual):
        return None, "bound_install_receipt+module_identity_unreadable"
    if actual.casefold() != expected.casefold():
        return None, "bound_install_receipt+module_pin_mismatch"
    return True, "bound_install_receipt+host_generation+pinned_commit"


def _modules(transaction: dict, workspace: Path, stamp: str | None,
             install_binding: dict | None) -> list[dict]:
    fetch = {x.get("ref"): _dict(x) for x in _list(transaction.get("fetch")) if isinstance(x, dict)}
    items = []
    for comp in _list(transaction.get("components")):
        comp = _dict(comp)
        ref = _text(comp.get("ref"), 300)
        if comp.get("kind") != "module" or not ref or not ref.startswith("module:"):
            continue
        detail = _dict(comp.get("detail"))
        binding = _dict(detail.get("binding"))
        module_id = _text(binding.get("placement_id") or detail.get("catalog_id") or ref.split(":", 1)[1], 200)
        if not module_id:
            continue
        fetched = _dict(fetch.get(ref))
        item = _item(module_id, "module", _text(detail.get("catalog_id"), 200) or module_id, "ocean_install_state",
                     category=_text(detail.get("kind"), 100), status=_text(comp.get("status"), 80),
                     visibility=_text(detail.get("visibility"), 80), repository=_text(detail.get("repository"), 300),
                     provides=_strings(detail.get("provides")), requires=_strings(detail.get("requires")))
        item["version"] = _text(detail.get("version"), 100)
        item["pin"]["commit"] = _text(_dict(fetched.get("detail")).get("sha") or binding.get("commit"), 80)
        item["pin"]["content_hash"] = _text(detail.get("archive_sha256"), 100)
        item["relations"] = [{"kind": "requires", "target": t, "target_type": "capability",
                              "requirement": "required", "basis": "declared"} for t in item["requires"]]
        installed, evidence = module_state(workspace, module_id, comp, fetched, install_binding)
        item["measured"].update(installed=installed, observed_at=stamp, connection_state="unverified",
                                host=install_binding.get("host_id") if install_binding else None,
                                evidence=evidence)
        items.append(item)
    return items


def _bundles(transaction: dict) -> list[dict]:
    components = [_dict(c) for c in _list(transaction.get("components"))]
    results = [_dict(r) for r in _list(_dict(transaction.get("verify")).get("results"))]
    items = []
    for result in results:
        bundle_id = _text(result.get("bundle_ref"), 200)
        if not bundle_id:
            continue
        ok = result.get("ok")
        item = _item(bundle_id, "bundle", bundle_id, "ocean_install_state",
                     status="verified" if ok is True else "unverified")
        item["pin"]["content_hash"] = _text(result.get("pinned_hash"), 100)
        item["pin"]["verified"] = ok if isinstance(ok, bool) else None
        for comp in components:
            if bundle_id in _strings(comp.get("from_bundles")) and _text(comp.get("ref"), 300):
                item["relations"].append({"kind": "contains", "target": comp["ref"],
                                          "target_type": _text(comp.get("kind"), 40) or "unknown",
                                          "requirement": _requirement(comp.get("requirement")), "basis": "declared"})
        items.append(item)
    return items


def _stacks(transaction: dict, plan: dict) -> list[dict]:
    composition = _dict(plan.get("composition")) or _dict(transaction.get("composition"))
    comp_id = _text(composition.get("id"), 200)
    if not comp_id or not SAFE_SEGMENT.fullmatch(comp_id):
        return []
    item = _item("systems/" + comp_id, "stack", comp_id, "ocean_install_state", category="composition",
                 status="installed", aliases=[comp_id])
    item["relations"] = [{"kind": "contains", "target": r["bundle_ref"], "target_type": "bundle",
                          "requirement": "required", "basis": "declared"}
                         for r in (_dict(x) for x in _list(_dict(transaction.get("verify")).get("results")))
                         if _text(r.get("bundle_ref"), 200)]
    return [item]


def _frontmatter_description(raw: bytes) -> str | None:
    lines = raw.decode("utf-8-sig", errors="replace").splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for line in lines[1:60]:
        if line.strip() == "---":
            break
        key, _, value = line.partition(":")
        if key.strip() == "description":
            return _text(value.strip().strip("'\""), 2000)
    return None


def _skills(transaction: dict, workspace: Path, sources: list[dict], stamp: str | None) -> list[dict]:
    src = _Source("ocean_skills_dir", "skill", "<workspace>/skills")
    sources.append(src.record)
    root = _child(workspace, "skills")
    if root is None or not root.is_dir():
        return []
    src.mark_available(None, _iso(root.stat().st_mtime))
    items = []
    for entry in _list(transaction.get("activate")):
        entry = _dict(entry)
        name = _text(entry.get("skill_name"), 200)
        if not name or not SAFE_SEGMENT.fullmatch(name):
            continue
        item = _item(name, "skill", name, "ocean_install_state", status=_text(entry.get("action"), 80))
        item["source_ids"].append(src.record["id"])
        item["path_label"] = "skills/" + name
        skill_file = _child(workspace, "skills", name, "SKILL.md")
        installed = bool(skill_file and skill_file.is_file())
        if installed:
            try:
                raw, _ = _read_bytes(skill_file, workspace, 64 * 1024)
                item["description"] = _frontmatter_description(raw)
            except (OSError, ValueError):
                installed = False
        item["measured"].update(installed=installed, observed_at=stamp, evidence="install_state+directory")
        items.append(item)
    return items


@functools.cache  # the running code does not change commit under a live process
def _code_commit() -> str | None:
    try:
        out = subprocess.run(["git", "-C", str(Path(__file__).resolve().parents[1]), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    value = out.stdout.strip()
    return value if out.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", value) else None


def _origin(workspace: Path, install: dict, install_bytes: bytes) -> dict:
    """Where this answer comes from: code commit and runtime instance (never the control channel)."""
    instance = None
    path = _child(workspace, RUNTIME_STATE)
    binding = _bound_install(workspace, install, install_bytes)
    if path and path.is_file() and binding is not None:
        try:
            raw, _ = _read_bytes(path, workspace, 1024 * 1024)
            runtime = _dict(json.loads(raw.decode("utf-8-sig")))
            if runtime_binding_matches(install, install_bytes, runtime, workspace):
                instance = _text(runtime.get("instance_id"), 80)
        except (OSError, ValueError, UnicodeError):
            instance = None
    return {"provider": "open-ocean", "code_commit": _code_commit(), "instance_id": instance,
            "workspace_label": "<workspace>"}


def _guard(sources: list[dict], source_id: str, kind: str, fn, default):
    try:
        return fn()
    except Exception as exc:  # one broken source must not stop the others
        if not any(s["id"] == source_id for s in sources):
            record = _Source(source_id, kind, "<workspace>/" + source_id).record
            sources.append(record)
        for s in sources:
            if s["id"] == source_id:
                s.update(availability="error", error=type(exc).__name__)
        return default


def observe(*, workspace: Path, kind: str | None = None, host: str | None = None,
            now: datetime | None = None) -> dict:
    if kind is not None and kind not in KINDS:
        raise ValueError("unsupported_kind")
    workspace = Path(workspace)
    local_host = _text(host, 80) or platform.node() or None
    sources: list[dict] = []
    errors: list[dict] = []
    transaction, plan, install, install_bytes = _guard(
        sources, "ocean_install_state", "composition",
        lambda: _load_install_snapshot(workspace, sources), ({}, {}, {}, b""),
    )
    install_binding = _bound_install(workspace, install, install_bytes)
    stamp = next((s["generated_at"] for s in sources if s["id"] == "ocean_install_state"), None)
    items: list[dict] = []
    if kind in (None, "module"):
        items += _guard(sources, "ocean_install_state", "composition",
                        lambda: _modules(transaction, workspace, stamp, install_binding), [])
    if kind in (None, "bundle"):
        items += _guard(sources, "ocean_install_state", "composition", lambda: _bundles(transaction), [])
    if kind in (None, "stack"):
        items += _guard(sources, "ocean_install_state", "composition", lambda: _stacks(transaction, plan), [])
    if kind in (None, "skill"):
        items += _guard(sources, "ocean_skills_dir", "skill", lambda: _skills(transaction, workspace, sources, stamp), [])
    if kind in (None, "satellite"):
        sources.append(_Source("satellite_catalog", "satellite", "none (no OCEAN source)").record)
    for source in sources:
        if source["availability"] == "error":
            errors.append({"source": source["id"], "reason": source["error"], "item": None})
    truncated = len(items) > MAX_ITEMS
    items = items[:MAX_ITEMS]
    counts = {name: sum(1 for i in items if i["type"] == name) for name in KINDS if kind in (None, name)}
    result = {"schema": SCHEMA, "generated_at": (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
              "host": {"id": local_host, "source": "declared" if host else "measured"},
              "sources": sources, "items": items, "counts": counts, "count": len(items),
              "errors": errors, "truncated": truncated,
              "architecture": {"basis": "declared", "source_id": "none", "available": False, "areas": [], "edges": [],
                               "layers": [], "icons": {}, "ui": {}, "edges_note": None},
              "origin": _origin(workspace, install, install_bytes)}
    counter = [0]
    result = _redact(result, counter)
    result["redactions"] = counter[0]
    return result
