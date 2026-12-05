"""User-facing lifecycle orchestration built on the Open Ocean transaction engine.

This module deliberately does not duplicate Resolve, Verify, Fetch, Place, Activate,
or Roll back.  It invokes :mod:`tools.ocean_dev` as the transaction boundary and adds
the missing product concern: selecting and operating one declared ``runtime.host``.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import math
import os
try:
    import pwd
except ImportError:  # Windows has no POSIX account database module.
    pwd = None
import re
import secrets
import signal
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import warnings
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from tools.install_binding import binding_for_runtime, new_install_binding
from tools.module_binding import bound_module_dir
from tools.fetch_place import FetchError, verify_bound_provider, verify_fetched_workspace_module
from tools.runtime_supervisor import _child_environment
from tools.source_pins import DEFAULT_SOURCE_PINS
from tools.gui_release import GuiReleaseError, verify_installed_gui
from tools.bach_catalog_handoff import (
    CatalogHandoffError,
    capture_selected_catalog,
    public_catalog_snapshot,
    transaction_catalog_bytes,
)


TOOLS_DIR = Path(__file__).resolve().parent
TRANSACTION_CLI = TOOLS_DIR / "ocean_dev.py"
SUPERVISOR_CLI = TOOLS_DIR / "runtime_supervisor.py"
RUNTIME_USER_CLI = TOOLS_DIR / "runtime_user.py"
OCEAN_RUNTIME_CLI = TOOLS_DIR / "ocean_runtime.py"
INSTALL_STATE = "ocean.install.json"
RUNTIME_STATE = "ocean.runtime.json"
RUNTIME_SPEC = "ocean.runtime-spec.json"
START_LOCK = "ocean.start.lock"
OCEAN_OPERATOR_PREFIX = "/control"
OCEAN_OPERATOR_TITLE = "OCEAN Full Dev"
OCEAN_OPERATOR_CONFIG = "unified-gui.config.json"
JSON_READ_ATTEMPTS = 20
JSON_READ_RETRY_SECONDS = 0.05


class LifecycleError(RuntimeError):
    """The composition cannot safely advance to the requested lifecycle state."""

    def __init__(self, message: str, *, exit_code: int = 4) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class RuntimeProvider:
    id: str
    ref: str
    local_path: Path
    entrypoints: dict[str, str]
    package: str | None
    detail: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ref": self.ref,
            "capability": "runtime.host",
            "local_path": str(self.local_path),
            "entrypoints": self.entrypoints,
            "package": self.package,
        }


def run_transaction(
    *,
    bundles_root: Path,
    system_manifest: Path,
    modules_catalog: Path,
    skills_registry: Path,
    workspace: Path,
    component_bindings: Path | None = None,
    source_pins: Path = DEFAULT_SOURCE_PINS,
    apply: bool = False,
    gui_archive: Path | None = None,
    gui_source_commit: str | None = None,
    gui_archive_sha256: str | None = None,
) -> dict[str, Any]:
    """Run the existing transaction CLI and return its JSON report."""
    command = [
        sys.executable,
        str(TRANSACTION_CLI),
        "--bundles-root", str(bundles_root),
        "--system-manifest", str(system_manifest),
        "--modules-catalog", str(modules_catalog),
        "--skills-registry", str(skills_registry),
        "--workspace", str(workspace),
        "--source-pins", str(source_pins),
        "--json",
    ]
    if component_bindings is not None:
        command.extend(["--component-bindings", str(component_bindings)])
    if any((gui_archive, gui_source_commit, gui_archive_sha256)):
        if not all((gui_archive, gui_source_commit, gui_archive_sha256)):
            raise LifecycleError("GUI-Archiv und beide Pins müssen gemeinsam angegeben werden.", exit_code=3)
        command.extend(["--gui-archive", str(gui_archive), "--gui-source-commit", str(gui_source_commit),
                        "--gui-archive-sha256", str(gui_archive_sha256)])
    if apply:
        command.append("--apply")
    proc = subprocess.run(
        command,
        cwd=TOOLS_DIR.parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "transaction failed without output"
        raise LifecycleError(
            f"Open-Ocean-Transaktion fehlgeschlagen (Exit {proc.returncode}): {detail}",
            exit_code=proc.returncode,
        )
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise LifecycleError(f"Open-Ocean-Transaktion lieferte kein gültiges JSON: {exc}") from exc
    if not isinstance(report, dict):
        raise LifecycleError("Open-Ocean-Transaktion lieferte kein JSON-Objekt")
    return report


def select_runtime_provider(components: list[dict[str, Any]]) -> RuntimeProvider:
    """Select exactly one resolved module declaring ``runtime.host``."""
    candidates = []
    for component in components:
        detail = component.get("detail") or {}
        if (
            component.get("kind") == "module"
            and component.get("status") == "resolved"
            and "runtime.host" in (detail.get("provides") or [])
        ):
            candidates.append(component)
    if not candidates:
        raise LifecycleError(
            "Die Komposition enthält keinen lokal aufgelösten Anbieter für runtime.host."
        )
    if len(candidates) != 1:
        refs = ", ".join(sorted(str(item.get("ref")) for item in candidates))
        raise LifecycleError(
            f"Die Komposition enthält mehrere runtime.host-Anbieter ({refs}); Auswahl muss deklarativ eindeutig sein."
        )
    component = candidates[0]
    detail = component["detail"]
    if detail.get("catalog_id") == "bach":
        binding = detail.get("binding")
        proof = binding.get("verification") if isinstance(binding, dict) else None
        if (
            component.get("ref") != "module:bach"
            or not isinstance(binding, dict)
            or binding.get("catalog_id") != "bach"
            or binding.get("placement_id") != "bach"
            or binding.get("provider_manifest") != "ellmos-module.v2.json"
            or "runtime.host" not in (binding.get("required_provides") or [])
            or binding.get("provider_verified") is not True
            or not isinstance(proof, dict)
            or proof.get("provider_id") != "bach"
            or proof.get("head") != binding.get("commit")
            or "runtime.host" not in (proof.get("verified_provides") or [])
            or proof.get("manifest") != str(Path(detail.get("local_path", "")) / "ellmos-module.v2.json")
        ):
            raise LifecycleError("BACH runtime.host benötigt einen verifizierten v2-Provider-Pin.")
    raw_path = detail.get("local_path")
    if not isinstance(raw_path, str) or not raw_path:
        raise LifecycleError(f"Runtime-Anbieter {component['ref']} hat keinen lokalen Quellpfad.")
    entrypoints = detail.get("entrypoints") or {}
    if not isinstance(entrypoints, dict) or not entrypoints.get("service"):
        raise LifecycleError(f"Runtime-Anbieter {component['ref']} deklariert keinen Service-Einstieg.")
    return RuntimeProvider(
        id=str(detail.get("catalog_id") or component["ref"].split(":", 1)[-1]),
        ref=str(component["ref"]),
        local_path=Path(raw_path).resolve(strict=False),
        entrypoints={str(k): str(v) for k, v in entrypoints.items()},
        package=str(detail["package"]) if detail.get("package") else None,
        detail=dict(detail),
    )


def lifecycle_plan(
    transaction_report: dict[str, Any],
    *,
    allow_planned_runtime: bool = False,
    workspace: Path | None = None,
) -> dict[str, Any]:
    components = transaction_report.get("components")
    if not isinstance(components, list):
        raise LifecycleError("Transaktionsbericht enthält keine Komponentenauflösung.")
    try:
        provider = select_runtime_provider(components)
        runtime = {**provider.as_dict(), "status": "resolved"}
        runtime_ready = True
    except LifecycleError:
        resolved_runtime_components = [
            item for item in components
            if isinstance(item, dict)
            and item.get("kind") == "module"
            and item.get("status") == "resolved"
            and isinstance(item.get("detail"), dict)
            and "runtime.host" in (item["detail"].get("provides") or [])
        ]
        if not allow_planned_runtime or resolved_runtime_components:
            raise
        if workspace is None:
            raise LifecycleError("Ein geplanter Runtime-Pfad benötigt den ausdrücklich angegebenen Workspace.")
        runtime = _planned_bound_runtime(transaction_report, workspace)
        runtime_ready = False
    required_missing = sorted(
        str(component.get("ref"))
        for component in components
        if component.get("requirement") == "required"
        and component.get("kind") in {"module", "skill"}
        and component.get("status") != "resolved"
    )
    composition = transaction_report.get("composition") or {}
    return {
        "schema": "ellmos.open-ocean-lifecycle-plan.v1",
        "composition": {
            "id": composition.get("id"),
            "mode": composition.get("mode"),
            "schema": composition.get("schema"),
        },
        "runtime": runtime,
        "readiness": {
            "runtime_host": runtime_ready,
            "runtime_host_status": "resolved" if runtime_ready else "planned",
            "required_components_missing": required_missing,
            "full_composition": not required_missing,
        },
        "transaction": transaction_report,
    }


def _planned_bound_runtime(transaction_report: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Describe one exact BACH binding without presenting its pin as ready.

    A source pin is only a declaration until Fetch/Place proves the repository,
    commit, clean workspace destination, and provider manifest. The preview is
    accepted only when the transaction's dry-run record agrees with the binding.
    """
    components = transaction_report.get("components")
    if not isinstance(components, list):
        raise LifecycleError("Die Komposition enthält keinen lokal aufgelösten Anbieter für runtime.host.")
    workspace_root = Path(workspace).resolve(strict=False)
    runtime_components = [
        item for item in components
        if isinstance(item, dict)
        and item.get("kind") == "module"
        and isinstance(item.get("detail"), dict)
        and "runtime.host" in (item["detail"].get("provides") or [])
    ]
    if len(runtime_components) != 1:
        raise LifecycleError("Für einen geplanten Laufzeit-Provider muss genau ein runtime.host deklariert sein.")
    component = runtime_components[0]
    detail = component["detail"]
    binding = detail.get("binding")
    entrypoints = detail.get("entrypoints")
    if (
        component.get("ref") != "module:bach"
        or component.get("status") != "unresolved"
        or detail.get("catalog_id") != "bach"
        or not isinstance(binding, dict)
        or binding.get("catalog_id") != "bach"
        or binding.get("placement_id") != "bach"
        or binding.get("provider_manifest") != "ellmos-module.v2.json"
        or "runtime.host" not in (binding.get("required_provides") or [])
        or detail.get("catalog_repository_matches_binding") is not True
        or not isinstance(binding.get("repository"), str)
        or not binding.get("repository")
        or not isinstance(binding.get("commit"), str)
        or len(binding["commit"]) != 40
        or any(char not in "0123456789abcdef" for char in binding["commit"])
        or detail.get("source_type") != "git-repository"
        or not isinstance(entrypoints, dict)
        or entrypoints.get("service") != "gui.server"
    ):
        raise LifecycleError("Der geplante BACH-Provider besitzt keine vollständige exakte Workspace-Bindung.")

    fetches = transaction_report.get("fetch")
    if not isinstance(fetches, list):
        raise LifecycleError("Der geplante BACH-Provider hat keinen Fetch/Place-Nachweis.")
    matches = [
        item for item in fetches
        if isinstance(item, dict) and item.get("ref") == component["ref"]
    ]
    if len(matches) != 1:
        raise LifecycleError("Der geplante BACH-Provider hat keinen eindeutigen Fetch/Place-Eintrag.")
    fetch = matches[0]
    fetch_detail = fetch.get("detail") if isinstance(fetch.get("detail"), dict) else {}
    expected_dest = (workspace_root / "modules" / "bach").resolve(strict=False)
    try:
        observed_dest = Path(fetch_detail.get("dest", "")).resolve(strict=False)
    except (OSError, TypeError, ValueError):
        observed_dest = None
    if (
        fetch.get("action") != "planned"
        or fetch_detail.get("pin_source") != "component-binding"
        or fetch_detail.get("catalog_id") != "bach"
        or fetch_detail.get("placement_id") != "bach"
        or fetch_detail.get("sha") != binding["commit"]
        or fetch_detail.get("repository") != binding["repository"]
        or observed_dest != expected_dest
    ):
        raise LifecycleError("Der BACH-Fetchplan stimmt nicht exakt mit dem Provider-Pin und Workspace-Ziel überein.")
    return {
        "id": "bach",
        "ref": "module:bach",
        "capability": "runtime.host",
        "status": "planned",
        "planned_path": str(expected_dest),
        "entrypoints": dict(entrypoints),
        "package": detail.get("package"),
        "source_pin": {
            "repository": binding["repository"],
            "commit": binding["commit"],
            "provider_manifest": binding["provider_manifest"],
            "verified": False,
        },
    }


def plan_from_paths(
    *,
    bundles_root: Path,
    system_manifest: Path,
    modules_catalog: Path,
    skills_registry: Path,
    workspace: Path,
    component_bindings: Path | None = None,
    source_pins: Path = DEFAULT_SOURCE_PINS,
    gui_archive: Path | None = None,
    gui_source_commit: str | None = None,
    gui_archive_sha256: str | None = None,
) -> dict[str, Any]:
    transaction = run_transaction(
        bundles_root=bundles_root,
        system_manifest=system_manifest,
        modules_catalog=modules_catalog,
        skills_registry=skills_registry,
        workspace=workspace,
        component_bindings=component_bindings,
        source_pins=source_pins,
        apply=False,
        gui_archive=gui_archive, gui_source_commit=gui_source_commit, gui_archive_sha256=gui_archive_sha256,
    )
    return lifecycle_plan(transaction, allow_planned_runtime=True, workspace=workspace)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def _restrict_to_current_user_windows(path: Path) -> None:
    """Fail-closed ACL lockdown for a secret-bearing file on Windows, where
    chmod()/Path.chmod() only ever toggle the read-only attribute bit and
    grant no real access control. Uses the platform's own icacls.exe (no new
    dependency): drop inherited ACEs and grant only the current user access.
    (T-20260903-113508213 Blocker 1)"""
    username = os.environ.get("USERNAME")
    if not username:
        raise OSError("cannot restrict private file ACL: USERNAME is unavailable")
    try:
        completed = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{username}:F"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise OSError(f"cannot restrict private file ACL for {path}: {exc}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "no diagnostic"
        raise OSError(
            f"cannot restrict private file ACL for {path}: icacls exited "
            f"{completed.returncode}: {detail}"
        )


def _write_json_private(path: Path, value: dict[str, Any]) -> None:
    """Like _write_json_atomic, but for a file whose content is a secret:
    permissions are set AT CREATION, not after the fact -- a chmod() called
    once write_text() has already created the file leaves a window where it
    briefly carries the default, wider permissions. POSIX gets the mode from
    the os.open() syscall itself; Windows (where that mode is meaningless)
    gets an owner-only ACL. (T-20260903-113508213 Blocker 1)"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temporary.unlink()
    except FileNotFoundError:
        pass
    payload = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        if os.name == "nt":
            _restrict_to_current_user_windows(temporary)
        temporary.replace(path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def write_runtime_projection(
    workspace: Path,
    transaction_report: dict[str, Any],
) -> tuple[Path, Path]:
    """Create the read-only compatibility projection consumed by ellmos-core's module page."""
    components = transaction_report["components"]
    fetch_by_ref = {item["ref"]: item for item in transaction_report.get("fetch", [])}
    modules = []
    locked = []
    for component in components:
        if component.get("kind") != "module":
            continue
        detail = component.get("detail") or {}
        binding = detail.get("binding") or {}
        module_id = str(
            binding.get("placement_id")
            or detail.get("catalog_id")
            or component["ref"].split(":", 1)[-1]
        )
        fetch = fetch_by_ref.get(component["ref"], {})
        fetch_action = fetch.get("action")
        resolved = component.get("status") == "resolved" or fetch_action in {
            "fetched",
            "present-pinned-provider",
        }
        optional = component.get("requirement") == "optional"
        fetch_detail = fetch.get("detail") or {}
        source_path = (
            fetch_detail.get("dest")
            if fetch_action in {"fetched", "present-pinned-provider"}
            else detail.get("local_path")
        )
        modules.append({
            "name": module_id,
            "kind": detail.get("kind") or "module",
            "bundles": component.get("from_bundles") or [],
            "enabled": resolved or not optional,
            "source": {
                "type": detail.get("source_type") or "unresolved",
                "repo": detail.get("repository"),
                "path": source_path,
            },
            "boundaries": {
                "net": (detail.get("boundaries") or {}).get("network", ""),
                "targets": [],
            },
            "wiring": {
                "provides": detail.get("provides") or [],
                "consumes": detail.get("requires") or [],
            },
        })
        if resolved:
            if fetch_action == "fetched":
                status = "cloned"
            elif fetch_action == "present-pinned-provider":
                status = "pinned-local"
            else:
                status = "local-present"
        else:
            status = "skipped" if optional else "error"
        locked.append({"name": module_id, "status": status})

    composition = transaction_report.get("composition") or {}
    manifest = {
        "schema": "ellmos-sovereign-manifest-v1",
        "name": composition.get("id") or "open-ocean",
        "tier": "DEV",
        "authority": "compatibility-projection-only",
        "modules": modules,
    }
    lock = {
        "schema": "ellmos.open-ocean-runtime-lock.v1",
        "manifest": manifest["name"],
        "tier": "DEV",
        "modules": locked,
    }
    manifest_path = workspace / "sovereign.manifest.json"
    lock_path = workspace / "sovereign.lock.json"
    _write_json_atomic(manifest_path, manifest)
    _write_json_atomic(lock_path, lock)
    return manifest_path, lock_path


def _ellmos_core_runtime_spec(
    provider: RuntimeProvider,
    components: list[dict[str, Any]],
    workspace: Path,
    manifest_path: Path,
    host: str,
    port: int,
) -> dict[str, Any]:
    if provider.id != "ellmos-core":
        raise LifecycleError(
            f"Für runtime.host {provider.id!r} ist noch kein OCEAN-Laufzeitadapter registriert."
        )
    package_root = provider.local_path / "src" / "ellmos_core"
    if not package_root.is_dir():
        raise LifecycleError(f"ellmos-core-Paket nicht unter {package_root} gefunden.")
    python_paths = []
    for component in components:
        if component.get("kind") != "module" or component.get("status") != "resolved":
            continue
        raw = (component.get("detail") or {}).get("local_path")
        if raw:
            source_dir = Path(raw) / "src"
            if source_dir.is_dir():
                python_paths.append(str(source_dir.resolve(strict=False)))
    inherited = os.environ.get("PYTHONPATH")
    if inherited:
        python_paths.append(inherited)
    base_url = f"http://{host}:{port}"
    operator_components = []
    shared_components = [item for item in components if item.get("kind") == "module"
                         and item.get("status") == "resolved"
                         and "shared-gui.host" in ((item.get("detail") or {}).get("provides") or [])]
    if len(shared_components) > 1:
        raise LifecycleError("Mehrere gemeinsame GUI-Releases sind nicht zulässig.")
    shared_gui = shared_components[0].get("detail") if shared_components else None
    if shared_gui:
        try:
            verify_installed_gui(Path(shared_gui["local_path"]), shared_gui["source_commit"], shared_gui["archive_sha256"])
        except (GuiReleaseError, KeyError) as exc:
            raise LifecycleError("Die gemeinsame GUI-Installation ist nicht verifizierbar.") from exc
    for component in components:
        if component.get("kind") != "module" or component.get("status") != "resolved":
            continue
        detail = component.get("detail") or {}
        provides = set(detail.get("provides") or [])
        if "unified-gui.host" in provides:
            operator_components.append(component)
    if len(operator_components) > 1:
        refs = ", ".join(sorted(str(item.get("ref")) for item in operator_components))
        raise LifecycleError(
            f"Die Komposition enthält mehrere Operator-Oberflächen ({refs}); Auswahl muss eindeutig sein."
        )
    operator_enabled = bool(operator_components or shared_gui)
    if operator_components and not shared_gui:
        operator_detail = operator_components[0].get("detail") or {}
        raw_operator_path = operator_detail.get("local_path")
        if not isinstance(raw_operator_path, str) or not raw_operator_path:
            raise LifecycleError("Die deklarierte OCEAN-Operator-Oberfläche hat keinen lokalen Quellpfad.")
        operator_path = Path(raw_operator_path) / "src" / "unified_gui"
        if not operator_path.is_dir():
            raise LifecycleError(
                f"Die deklarierte OCEAN-Operator-Oberfläche fehlt unter {operator_path}."
            )
    runtime_url = f"{base_url}{OCEAN_OPERATOR_PREFIX}/" if operator_enabled else base_url
    runtime_env = {
        "PYTHONPATH": os.pathsep.join(dict.fromkeys(python_paths)),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "ELLMOS_CORE_DEBUG": "0",
        "ELLMOS_CORE_SECRET_KEY": secrets.token_urlsafe(48),
        "ELLMOS_CORE_SECURE_COOKIES": "0",
        "ELLMOS_CORE_HOST": host,
        "ELLMOS_CORE_PORT": str(port),
        "ELLMOS_CORE_DB_PATH": str((workspace / "state" / "ellmos_core.db").resolve(strict=False)),
        "ELLMOS_CORE_MANIFEST_PATH": str(manifest_path.resolve(strict=False)),
    }
    if operator_enabled:
        _write_json_atomic(
            workspace / OCEAN_OPERATOR_CONFIG,
            {"title": OCEAN_OPERATOR_TITLE},
        )
        runtime_env.update({
            "ELLMOS_CORE_CONSOLE_ENABLED": "0" if shared_gui else "1",
            "ELLMOS_CORE_CONSOLE_PREFIX": OCEAN_OPERATOR_PREFIX,
            "OCEAN_OPERATOR_TITLE": OCEAN_OPERATOR_TITLE,
        })
    if shared_gui:
        runtime_env.update({"OCEAN_WORKSPACE": str(workspace.resolve(strict=False)),
                            "OCEAN_GUI_SOURCE_COMMIT": shared_gui["source_commit"],
                            "OCEAN_GUI_ARCHIVE_SHA256": shared_gui["archive_sha256"]})
    runtime_command = (
        [sys.executable, str(OCEAN_RUNTIME_CLI)]
        if operator_enabled
        else [sys.executable, "-m", "ellmos_core.cli", "serve"]
    )
    return {
        "runtime_id": provider.id,
        "command": runtime_command,
        "cwd": str(workspace.resolve(strict=False) if operator_enabled else provider.local_path),
        "env": runtime_env,
        "runtime_url": runtime_url,
        "health_url": f"{base_url}/api/health",
    }


def _bach_import_roots(
    system_root: Path,
    workspace: Path,
    components: list[dict[str, Any]],
    fetch_receipts: list[dict[str, Any]] | None,
) -> list[str]:
    """Use Task-Master's selection package when composed and locally verified."""
    roots = [str(system_root.resolve(strict=True))]
    selected = [item for item in components if item.get("ref") == "module:task-master"
                and item.get("status") == "resolved"]
    fetched = [item for item in (fetch_receipts or []) if item.get("ref") == "module:task-master"
               and item.get("action") == "fetched"]
    if selected and fetched:
        if len(selected) != 1 or len(fetched) != 1:
            raise LifecycleError("Task-Master ist nicht eindeutig an diese BACH-Komposition gebunden.")
        try:
            source = bound_module_dir(selected[0], "task-master", workspace / "modules")
            detail = fetched[0]["detail"]
            repository = selected[0]["detail"]["repository"]
            proof = verify_fetched_workspace_module(source, workspace, "task-master", repository, detail["sha"])
            if proof != detail.get("verification"):
                raise ValueError("task-master-source-proof-mismatch")
            for name in ("__init__.py", "worker_selection.py"):
                packaged_file = source / "taskplan" / name
                if packaged_file.resolve(strict=True) != packaged_file or not packaged_file.is_file():
                    raise ValueError("invalid-taskplan-package-path")
        except (OSError, ValueError, KeyError, TypeError, FetchError) as exc:
            raise LifecycleError("Das komponierte Task-Master-Paket ist lokal nicht mehr verifizierbar.") from exc
        roots.append(str(source))

    hook_modules = (
        ("module:WORKFLOWHOOKER", "WORKFLOWHOOKER", None, "workflowhooker", ("__init__.py", "cli.py")),
        ("module:hook-master", "hook-master", "src", "hook_master", ("__init__.py",)),
    )
    selected = {
        ref: [item for item in components if item.get("ref") == ref]
        for ref, *_ in hook_modules
    }
    if any(len(items) > 1 for items in selected.values()):
        raise LifecycleError("WorkflowHooker und hook-master sind nicht eindeutig an diese BACH-Komposition gebunden.")
    if not all(selected.values()):
        # A lone WorkflowHooker is a supported legacy composition. A lone
        # hook-master is inert; neither half adds an import root.
        return roots

    receipts = {
        ref: [item for item in (fetch_receipts or []) if item.get("ref") == ref]
        for ref, *_ in hook_modules
    }
    if any(len(items) != 1 for items in receipts.values()):
        raise LifecycleError("WorkflowHooker und hook-master benötigen je genau einen frischen Fetch-Beleg.")
    try:
        for ref, catalog_id, source_subdir, package_name, required_files in hook_modules:
            component = selected[ref][0]
            receipt = receipts[ref][0]
            if (
                component.get("kind") != "module"
                or component.get("status") != "resolved"
                or receipt.get("action") != "fetched"
            ):
                raise ValueError("hook-module-is-not-a-resolved-fresh-fetch")
            component_detail = component["detail"]
            receipt_detail = receipt["detail"]
            repository = component_detail["repository"]
            source = bound_module_dir(component, catalog_id, workspace / "modules")
            proof = verify_fetched_workspace_module(
                source, workspace, catalog_id, repository, receipt_detail["sha"],
            )
            if proof != receipt_detail.get("verification"):
                raise ValueError("hook-module-source-proof-mismatch")
            python_root = source if source_subdir is None else source / source_subdir
            package_root = python_root / package_name
            if (
                python_root.is_symlink()
                or python_root.resolve(strict=True) != python_root
                or not python_root.is_dir()
                or package_root.is_symlink()
                or package_root.resolve(strict=True) != package_root
                or not package_root.is_dir()
            ):
                raise ValueError("invalid-hook-module-package-root")
            for name in required_files:
                packaged_file = package_root / name
                if (
                    packaged_file.is_symlink()
                    or packaged_file.resolve(strict=True) != packaged_file
                    or not packaged_file.is_file()
                ):
                    raise ValueError("invalid-hook-module-package-file")
            roots.append(str(python_root))
    except (OSError, ValueError, KeyError, TypeError, FetchError) as exc:
        raise LifecycleError("Das komponierte WorkflowHooker-/hook-master-Paar ist lokal nicht mehr verifizierbar.") from exc
    return roots


def _bach_lock_scanner_path(
    workspace: Path,
    components: list[dict[str, Any]],
    fetch_receipts: list[dict[str, Any]] | None,
) -> str | None:
    """Use Lock-Master only from its exact, clean fetched workspace checkout."""
    selected = [item for item in components if item.get("ref") == "module:lock-master"
                and item.get("status") == "resolved"]
    fetched = [item for item in (fetch_receipts or []) if item.get("ref") == "module:lock-master"
               and item.get("action") == "fetched"]
    if not selected or not fetched:
        return None
    if len(selected) != 1 or len(fetched) != 1:
        raise LifecycleError("Lock-Master ist nicht eindeutig an diese BACH-Komposition gebunden.")
    try:
        source = bound_module_dir(selected[0], "lock-master", workspace / "modules")
        detail = fetched[0]["detail"]
        repository = selected[0]["detail"]["repository"]
        proof = verify_fetched_workspace_module(source, workspace, "lock-master", repository, detail["sha"])
        if proof != detail.get("verification"):
            raise ValueError("lock-master-source-proof-mismatch")
        scanner = source / "lock_scan.py"
        canonical_files = (
            scanner,
            source / "pure-locking" / "lock_scan.py",
            source / "pure-locking" / "lock_utils.py",
            source / "pure-locking" / "lock_roots.example.json",
        )
        for path in canonical_files:
            if path.is_symlink() or path.resolve(strict=True) != path or not path.is_file():
                raise ValueError("invalid-lock-master-scanner-path")
        return str(scanner)
    except (OSError, ValueError, KeyError, TypeError, FetchError) as exc:
        raise LifecycleError("Das komponierte Lock-Master-Paket ist lokal nicht mehr verifizierbar.") from exc


def _ensure_bach_lock_roots_file(
    workspace: Path,
    state_root: Path,
    runtime_root: Path,
    lock_scanner: str,
) -> Path:
    """Publish the workspace-bounded Lock-Master configuration without replacing it."""
    workspace_root = Path(workspace).resolve(strict=True)
    state_root = _workspace_owned_path(workspace_root, state_root, "BACH lock root")
    runtime_root = _workspace_owned_path(workspace_root, runtime_root, "BACH lock configuration")
    scanner = _workspace_owned_path(workspace_root, Path(lock_scanner), "Lock-Master scanner")
    example_path = scanner.parent / "pure-locking" / "lock_roots.example.json"
    example_path = _workspace_owned_path(workspace_root, example_path, "Lock-Master root schema")
    if scanner.is_symlink() or not scanner.is_file() or example_path.is_symlink() or not example_path.is_file():
        raise LifecycleError("Lock-Master-Scanner oder sein Root-Schema ist nicht verfügbar.")
    try:
        example = json.loads(example_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LifecycleError("Das Lock-Master-Root-Schema ist nicht lesbar.") from exc
    if not isinstance(example, dict):
        raise LifecycleError("Das Lock-Master-Root-Schema ist ungültig.")
    default_max_depth = example.get("default_max_depth")
    shallow_depth = example.get("shallow_depth")
    skip_dirs = example.get("skip_dirs")
    if (type(default_max_depth) is not int or default_max_depth < 1
            or type(shallow_depth) is not int or shallow_depth < 1
            or not isinstance(skip_dirs, list)
            or any(not isinstance(item, str) or not item for item in skip_dirs)):
        raise LifecycleError("Das Lock-Master-Root-Schema enthält ungültige Scan-Grenzen.")

    value = {
        "_comment": "Ocean-managed BACH runtime roots. State only; do not edit.",
        "default_max_depth": default_max_depth,
        "shallow_depth": shallow_depth,
        "skip_dirs": skip_dirs,
        "roots": [{"path": str(state_root)}],
        "caches": [],
    }
    target = _workspace_owned_path(workspace_root, runtime_root / "lock-roots.json",
                                   "BACH lock configuration")
    payload = (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    def verify_existing() -> Path:
        if target.is_symlink() or not target.is_file():
            raise LifecycleError("Die vorhandene BACH-Lock-Root-Konfiguration ist keine reguläre Datei.")
        try:
            info = target.stat()
            current = target.read_bytes()
        except OSError as exc:
            raise LifecycleError("Die vorhandene BACH-Lock-Root-Konfiguration ist nicht lesbar.") from exc
        if info.st_nlink != 1 or current != payload:
            raise LifecycleError("Die vorhandene BACH-Lock-Root-Konfiguration weicht vom verifizierten Workspace ab.")
        return target

    if target.exists() or target.is_symlink():
        return verify_existing()

    staging = _workspace_owned_path(
        workspace_root,
        runtime_root / f".lock-roots.{uuid.uuid4().hex}.tmp",
        "BACH lock configuration staging",
    )
    fd = None
    try:
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(staging, target)
        except FileExistsError:
            return verify_existing()
        except OSError as exc:
            raise LifecycleError("Die BACH-Lock-Root-Konfiguration konnte nicht ohne Überschreiben angelegt werden.") from exc
        try:
            staging.unlink()
        except OSError as exc:
            # The target is ours, but leaving the staging hard link would make
            # the published file fail the single-link integrity check.
            with contextlib.suppress(OSError):
                target.unlink()
            raise LifecycleError("Die temporäre BACH-Lock-Root-Datei konnte nicht entfernt werden.") from exc
        _workspace_owned_path(workspace_root, target, "BACH lock configuration")
        return verify_existing()
    except OSError as exc:
        raise LifecycleError("Die BACH-Lock-Root-Konfiguration konnte nicht erstellt werden.") from exc
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            staging.unlink()


def _bach_host_inference_dir() -> str | None:
    """Use the effective macOS account home for host-wide Ollama coordination."""
    if getattr(sys, "platform", None) != "darwin":
        return None
    if pwd is None:
        raise LifecycleError("Der macOS-Hostpfad für die lokale Inferenz ist nicht sicher ermittelbar.")
    try:
        uid = os.getuid()
        account = pwd.getpwuid(uid)
        if account.pw_uid != uid or not isinstance(account.pw_dir, str) or not account.pw_dir:
            raise ValueError("untrusted-effective-account")
        home = Path(account.pw_dir)
        if not home.is_absolute() or home.is_symlink() or not home.is_dir():
            raise ValueError("invalid-effective-home")
        if home.resolve(strict=True) != home:
            raise ValueError("redirected-effective-home")
        target = home / ".bach" / "runtime" / "local-inference"
        current = home
        for component in (".bach", "runtime", "local-inference"):
            current = current / component
            try:
                info = current.lstat()
            except FileNotFoundError:
                break
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("redirected-or-invalid-host-inference-path")
            if current.resolve(strict=True) != current:
                raise ValueError("redirected-host-inference-path")
        if not target.is_absolute() or target.resolve(strict=False) != target:
            raise ValueError("noncanonical-host-inference-path")
        return str(target)
    except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
        raise LifecycleError(
            "Der macOS-Hostpfad für die lokale Inferenz ist nicht sicher ermittelbar."
        ) from exc


def _bach_runtime_spec(
    provider: RuntimeProvider,
    components: list[dict[str, Any]],
    workspace: Path,
    manifest_path: Path,
    host: str,
    port: int,
    *,
    fetch_receipts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the explicit BACH GUI-server adapter for a workspace-local runtime."""
    if provider.id != "bach" or provider.entrypoints.get("service") not in {
        "gui.server", "python -m gui.server",
    }:
        raise LifecycleError(
            "Der BACH-Laufzeitanbieter muss `bach` sein und den Service `gui.server` deklarieren."
        )
    if host != "127.0.0.1":
        raise LifecycleError("Der BACH-OCEAN-Adapter bindet ausschließlich an 127.0.0.1.")
    provider_components = [item for item in components if item.get("ref") == "module:bach"]
    if len(provider_components) != 1:
        raise LifecycleError("Der BACH-Laufzeitanbieter ist nicht eindeutig an die Komposition gebunden.")
    try:
        bound_provider = bound_module_dir(provider_components[0], "bach", workspace / "modules")
    except ValueError as exc:
        raise LifecycleError("Der BACH-Laufzeitanbieter liegt nicht gebunden im Workspace.") from exc
    if bound_provider != provider.local_path:
        raise LifecycleError("Der BACH-Laufzeitpfad weicht vom gebundenen Modulpfad ab.")
    binding = (provider_components[0].get("detail") or {}).get("binding")
    if not isinstance(binding, dict):
        raise LifecycleError("Der BACH-Laufzeitanbieter besitzt keine v2-Provider-Bindung.")
    try:
        proof = verify_bound_provider(bound_provider, binding)
    except FetchError as exc:
        raise LifecycleError("Der BACH-Provider-Pin ist lokal nicht mehr verifizierbar.") from exc
    if proof != binding.get("verification") or binding.get("provider_verified") is not True:
        raise LifecycleError("Der BACH-Provider stimmt nicht mit seinem gespeicherten Verifikationsbeleg überein.")
    with_control = "bach.control.local" in (proof.get("verified_provides") or [])
    system_root = bound_provider / "system"
    server_module = system_root / "gui" / "server.py"
    if not server_module.is_file():
        raise LifecycleError(f"BACH-GUI-Service fehlt unter {server_module}.")
    kit_manifest_path = system_root / "gui" / "kit_manifest.json"
    try:
        kit_manifest = json.loads(kit_manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise LifecycleError("BACH hat keinen lesbaren Pin für sein gemeinsames GUI-Kit.") from exc
    if not isinstance(kit_manifest, dict):
        raise LifecycleError("BACH-GUI-Kit-Pin ist kein JSON-Objekt.")
    kit_commit = kit_manifest.get("pinned_source_commit")
    kit_archive_sha256 = kit_manifest.get("release_archive_sha256")
    kit_version = kit_manifest.get("version")
    kit_page_count = kit_manifest.get("expected_page_count")
    kit_archive = kit_manifest.get("release_archive")
    if (
        kit_manifest.get("schema") != "ellmos-system-gui.kit-manifest.v1"
        or kit_manifest.get("dist_manifest_schema") != "ellmos-system-gui.dist.v1"
        or not isinstance(kit_commit, str) or len(kit_commit) != 40
        or any(char not in "0123456789abcdef" for char in kit_commit)
        or not isinstance(kit_archive_sha256, str) or len(kit_archive_sha256) != 64
        or any(char not in "0123456789abcdef" for char in kit_archive_sha256)
        or not isinstance(kit_version, str) or not kit_version
        or isinstance(kit_page_count, bool) or not isinstance(kit_page_count, int) or kit_page_count < 1
        or not isinstance(kit_archive, str) or Path(kit_archive).name != kit_archive or not kit_archive.endswith(".zip")
    ):
        raise LifecycleError("BACH-GUI-Kit-Pin ist unvollständig oder ungültig.")

    gui_components = [
        item for item in components
        if item.get("kind") == "module"
        and item.get("status") == "resolved"
        and "shared-gui.host" in ((item.get("detail") or {}).get("provides") or [])
    ]
    if len(gui_components) != 1:
        raise LifecycleError("BACH benötigt genau eine deklarierte gemeinsame GUI-Installation.")
    gui_detail = gui_components[0].get("detail") or {}
    if (
        kit_commit != gui_detail.get("source_commit")
        or kit_archive_sha256 != gui_detail.get("archive_sha256")
    ):
        raise LifecycleError("BACH-GUI-Kit-Pin und OCEAN-GUI-Archiv-Pin stimmen nicht überein.")
    try:
        if gui_components[0].get("ref") != "module:ellmos-system-gui":
            raise ValueError("unexpected shared GUI module ref")
        gui_root = bound_module_dir(gui_components[0], "ellmos-system-gui", workspace / "modules")
        if str(gui_root) != gui_detail.get("local_path"):
            raise ValueError("shared GUI path does not match composition binding")
        verified_gui = verify_installed_gui(
            gui_root,
            gui_detail["source_commit"],
            gui_detail["archive_sha256"],
        )
    except (GuiReleaseError, KeyError, TypeError, ValueError) as exc:
        raise LifecycleError("Die gemeinsame GUI-Installation ist nicht verifizierbar.") from exc
    if not verified_gui.installed_verified or not (gui_root / "dist").is_dir():
        raise LifecycleError("Die verifizierte gemeinsame GUI-Distribution fehlt.")

    try:
        workspace_root = workspace.resolve(strict=True)
    except OSError as exc:
        raise LifecycleError("BACH benötigt einen vorhandenen Workspace.") from exc
    if not workspace_root.is_dir():
        raise LifecycleError("BACH benötigt einen vorhandenen Workspace-Ordner.")
    # Activated OCEAN skills are workspace-owned sources. Keep the existing
    # BACH user-skill root (under isolated HOME) and add only this canonical,
    # non-redirected workspace directory as a read source.
    workspace_skills_root = _workspace_owned_path(
        workspace_root, workspace_root / "skills", "BACH workspace skills",
    )
    import_roots = _bach_import_roots(system_root, workspace_root, components, fetch_receipts)
    lock_scanner = _bach_lock_scanner_path(workspace_root, components, fetch_receipts)
    state_root = workspace_root / "state"
    home_root = state_root / "home"
    local_root = state_root / "local"
    data_root = state_root / "data"
    catalog_root = data_root / "catalog"
    runtime_root = state_root / "runtime"
    temp_root = state_root / "tmp"
    modules_root = catalog_root / "modules"
    repos_root = catalog_root / "repos"
    skills_repo_root = catalog_root / "skills"
    owned_paths = {
        "state": state_root,
        "profile": home_root,
        "roaming profile": home_root / "AppData" / "Roaming",
        "local profile": home_root / "AppData" / "Local",
        "XDG config": home_root / ".config",
        "XDG data": home_root / ".local" / "share",
        "XDG cache": home_root / ".cache",
        "local data": local_root,
        "BACH data": data_root,
        "BACH database": data_root / "bach.db",
        "BACH backups": data_root / "backups",
        "BACH slots": data_root / "slots_config.json",
        "BACH catalog": catalog_root,
        "module catalog": modules_root,
        "skill catalog": skills_repo_root / "registry" / "components.json",
        "GitHubbot catalog": catalog_root / "githubbot" / "config",
        "sync catalog": catalog_root / "sync",
        "repository catalog": repos_root,
        "runtime data": runtime_root,
        "temporary files": temp_root,
        "OneDrive fallback sentinel": state_root / "onedrive-empty",
    }
    for label, path in owned_paths.items():
        _workspace_owned_path(workspace_root, path, label)
    runtime_env = {
        # BACH has several legacy Path.home() consumers. Pin all user-state
        # roots into this composition so the adapter cannot fall back to the
        # operator's home or OneDrive configuration.
        "HOME": str(home_root),
        "USERPROFILE": str(home_root),
        "HOMEDRIVE": str(home_root.drive),
        "HOMEPATH": str(home_root)[len(home_root.drive):],
        "APPDATA": str(home_root / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(home_root / "AppData" / "Local"),
        "XDG_CONFIG_HOME": str(home_root / ".config"),
        "XDG_DATA_HOME": str(home_root / ".local" / "share"),
        "XDG_CACHE_HOME": str(home_root / ".cache"),
        "OneDrive": str(state_root / "onedrive-empty"),
        "TEMP": str(temp_root),
        "TMP": str(temp_root),
        "TMPDIR": str(temp_root),
        "ELLMOS_MODULES_ROOT": str(modules_root),
        "ELLMOS_SKILLS_REPO": str(skills_repo_root),
        "REPOS_ROOT": str(repos_root),
        "PYTHONPATH": os.pathsep.join(import_roots),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        # This provider is a workspace-owned standalone runtime. BACH's
        # native task client requires this explicit mode before it permits
        # local task acquisition; inherit_env=False prevents ambient role
        # settings from selecting another authority.
        "BACH_MODE": "isolated",
        "BACH_DB": str((data_root / "bach.db").resolve(strict=False)),
        "BACH_DATA_DIR": str(data_root),
        "BACH_RUNTIME_DIR": str(runtime_root),
        "BACH_LOCAL_DIR": str(local_root),
        "BACH_BACKUPS_DIR": str(data_root / "backups"),
        "BACH_SLOTS_CONFIG_PATH": str(data_root / "slots_config.json"),
        "BACH_CATALOG_AI_ROOT": str(catalog_root),
        "BACH_SKILLS_ROOTS": json.dumps([str(workspace_skills_root)]),
        "BACH_OCEAN_INSTALL_WORKSPACE": str(workspace_root),
        "BACH_OCEAN_CODE_ROOT": str(Path(__file__).resolve().parents[1]),
        "BACH_CATALOG_SKILLS_REGISTRY": str(catalog_root / "skills" / "registry" / "components.json"),
        "BACH_CATALOG_GITHUBBOT_CONFIG": str(catalog_root / "githubbot" / "config"),
        "BACH_CATALOG_SYNC_ROOT": str(catalog_root / "sync"),
        "BACH_ALLOW_ONEDRIVE_DB_FALLBACK": "0",
        "BACH_IDLE_WORKER": "0",
        "BACH_CONTROL_HOST": "127.0.0.1",
        "BACH_CONTROL_PORT": "0",
        "BACH_CONTROL_ALLOW_REMOTE": "0",
        "ELLMOS_SYSTEM_GUI_DIST": str((gui_root / "dist").resolve(strict=False)),
    }
    if lock_scanner is not None:
        runtime_env["BACH_HARVEST_LOCK_SCAN"] = lock_scanner
    host_inference_dir = _bach_host_inference_dir()
    if host_inference_dir is not None:
        runtime_env["BACH_HOST_INFERENCE_DIR"] = host_inference_dir
    # POSIX virtual environments use a symlink beside pyvenv.cfg. Executing
    # the link target directly loses the environment and its dependencies.
    python_executable = Path(sys.executable).absolute()
    if not python_executable.is_file():
        raise LifecycleError("Der deklarierte BACH-Python-Interpreter ist keine erreichbare Datei.")
    _validate_bach_dependencies(python_executable, workspace, runtime_env)
    for path in (
        home_root, local_root, data_root, data_root / "backups", catalog_root,
        catalog_root / "skills" / "registry", catalog_root / "githubbot", catalog_root / "sync",
        runtime_root, modules_root, repos_root, temp_root, state_root / "onedrive-empty",
    ):
        _workspace_owned_path(workspace_root, path, "BACH runtime directory")
        path.mkdir(parents=True, exist_ok=True)
        _workspace_owned_path(workspace_root, path, "BACH runtime directory")
    if lock_scanner is not None:
        lock_roots_file = _ensure_bach_lock_roots_file(
            workspace_root, state_root, runtime_root, lock_scanner,
        )
        runtime_env["BACH_LOCK_ROOTS_FILE"] = str(lock_roots_file)
    _bootstrap_bach_database(
        python_executable=python_executable,
        workspace_root=workspace_root,
        system_root=system_root,
        data_root=data_root,
        runtime_env=runtime_env,
    )
    service = ["-m", "gui.server"]
    if sys.flags.isolated:
        # Embedded CPython ignores PYTHONPATH. Pass the verified import roots
        # explicitly while keeping the same BACH module entry point.
        service = [
            "-c",
            'import json, runpy, sys; sys.path[:0] = json.loads(sys.argv.pop(1)); '
            'runpy.run_module("gui.server", run_name="__main__", alter_sys=True)',
            json.dumps(import_roots),
        ]
    command = [str(python_executable), *service, "--host", host, "--port", str(port)]
    if with_control:
        command.append("--with-control")
    base_url = f"http://127.0.0.1:{port}"
    return {
        "runtime_id": provider.id,
        "inherit_env": False,
        "command": command,
        "cwd": str(workspace.resolve(strict=False)),
        "env": runtime_env,
        "bind": {"host": host, "port": port},
        "runtime_url": base_url,
        "health_url": f"{base_url}/api/health",
    }


def _bootstrap_bach_database(
    *,
    python_executable: Path,
    workspace_root: Path,
    system_root: Path,
    data_root: Path,
    runtime_env: dict[str, str],
) -> bool:
    """Atomically create only a missing, workspace-owned BACH database.

    App.db owns BACH's schema and migration initialization. Run it in the
    provider's isolated interpreter against a same-volume staging path, then
    publish with a no-replace hard link. A new workspace starts without any
    repository authority. Record that fact before publishing its database so
    explicit result-only tasks can use BACH's existing admission checks.
    Existing databases and repository registries are never overwritten.
    """
    final_path = _workspace_owned_path(workspace_root, data_root / "bach.db", "BACH database")
    try:
        existing_mode = final_path.lstat().st_mode
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(existing_mode):
            raise LifecycleError("Der vorhandene BACH-Datenbankpfad ist keine reguläre Datei.")
        return False

    staging_dir: Path | None = None
    published = False
    new_registry: tuple[Path, Path] | None = None
    try:
        staging_dir = Path(tempfile.mkdtemp(prefix=".bach-db-bootstrap-", dir=data_root))
        _workspace_owned_path(workspace_root, staging_dir, "BACH-Datenbank-Staging")
        staged_path = staging_dir / "bach.db"
        _workspace_owned_path(workspace_root, staged_path, "BACH-Datenbank-Staging")
        bootstrap_env = dict(runtime_env)
        bootstrap_env["PYTHONPATH"] = str(system_root.resolve(strict=True))
        bootstrap_env["BACH_DB"] = str(staged_path)
        bootstrap_code = r"""
import socket
def _deny_network(*args, **kwargs):
    raise RuntimeError("network_disabled_during_bach_db_bootstrap")
socket.socket.connect = _deny_network
socket.socket.connect_ex = _deny_network
socket.create_connection = _deny_network
from pathlib import Path
import sqlite3
import sys
system = Path(sys.argv[1])
sys.path.insert(0, str(system))
from core.app import App
app = App(base_path=system)
db = app.db
with db.connect() as conn:
    result = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if result and result[0]:
        raise RuntimeError("database_checkpoint_busy")
    mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()
    if not mode or mode[0].lower() != "delete":
        raise RuntimeError("database_journal_not_quiescent")
uri = Path(db.db_path).resolve().as_uri() + "?mode=ro"
with sqlite3.connect(uri, uri=True) as conn:
    check = conn.execute("PRAGMA quick_check").fetchone()
    if not check or check[0] != "ok":
        raise RuntimeError("database_quick_check_failed")
    table_count = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()[0]
    if table_count < 1:
        raise RuntimeError("database_schema_missing")
    migration_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='_migrations'").fetchone()
    if not migration_table or conn.execute("SELECT COUNT(*) FROM _migrations").fetchone()[0] < 1:
        raise RuntimeError("database_migration_baseline_missing")
"""
        bootstrap_timeout = 60
        try:
            proc = subprocess.run(
                [str(python_executable), "-c", bootstrap_code, str(system_root)],
                cwd=workspace_root,
                env=_child_environment({"inherit_env": False, "env": bootstrap_env}),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=bootstrap_timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise LifecycleError(
                f"Die isolierte BACH-Erstinitialisierung hat das Zeitlimit von {bootstrap_timeout} Sekunden überschritten."
            ) from exc
        except OSError as exc:
            detail = ""
            winerror = getattr(exc, "winerror", None)
            if isinstance(winerror, int):
                detail = f" (Windows-Fehler {winerror})"
            elif isinstance(exc.errno, int):
                detail = f" (Systemfehler {exc.errno})"
            raise LifecycleError(
                f"Bei der isolierten BACH-Erstinitialisierung ist ein Betriebssystemfehler aufgetreten{detail}."
            ) from exc
        if proc.returncode != 0:
            diagnostic = (proc.stderr.strip() or proc.stdout.strip() or "Initialisierung fehlgeschlagen")[:1000]
            raise LifecycleError(f"Die isolierte BACH-Erstinitialisierung ist fehlgeschlagen ({diagnostic}).")
        if not staged_path.is_file() or staged_path.stat().st_size == 0:
            raise LifecycleError("Die isolierte BACH-Erstinitialisierung hat keine vollständige Datenbank erzeugt.")
        _workspace_owned_path(workspace_root, staging_dir, "BACH-Datenbank-Staging")
        _workspace_owned_path(workspace_root, staged_path, "BACH-Datenbank-Staging")
        for sidecar in (Path(f"{staged_path}-wal"), Path(f"{staged_path}-shm"), Path(f"{staged_path}-journal")):
            if sidecar.exists():
                raise LifecycleError("Die isolierte BACH-Datenbank besitzt noch offene SQLite-Seitendateien.")
        _workspace_owned_path(workspace_root, final_path, "BACH database")
        if runtime_env.get("BACH_MODE") == "isolated":
            if final_path.exists():
                raise LifecycleError("Die BACH-Datenbank wurde während der Erstinitialisierung anderweitig angelegt.")
            new_registry = _publish_empty_bach_worker_registry(workspace_root, staging_dir, runtime_env)
        try:
            os.link(staged_path, final_path)
        except FileExistsError:
            raise LifecycleError("Die BACH-Datenbank wurde während der Erstinitialisierung anderweitig angelegt.")
        except OSError as exc:
            raise LifecycleError("Die neue BACH-Datenbank konnte nicht atomar ohne Überschreiben veröffentlicht werden.") from exc
        published = True
    except BaseException:
        if new_registry is not None and not published:
            staged_registry, final_registry = new_registry
            try:
                database_committed = False
                with contextlib.suppress(FileNotFoundError):
                    database_committed = os.path.samestat(staged_path.stat(), final_path.lstat())
                if not database_committed and os.path.samestat(staged_registry.stat(), final_registry.lstat()):
                    final_registry.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                warnings.warn(
                    "Die neue leere BACH-Repo-Registry konnte nach fehlgeschlagenem Erststart nicht bereinigt werden.",
                    RuntimeWarning,
                    stacklevel=2,
                )
        if staging_dir is not None:
            try:
                shutil.rmtree(staging_dir)
            except OSError:
                warnings.warn(
                    "Der fehlgeschlagene BACH-Erststart konnte sein temporäres Staging-Verzeichnis nicht vollständig bereinigen; der ursprüngliche Fehler bleibt maßgeblich.",
                    RuntimeWarning,
                    stacklevel=2,
                )
        raise
    if staging_dir is not None:
        try:
            shutil.rmtree(staging_dir)
        except OSError as exc:
            if published:
                raise LifecycleError(
                    "Die BACH-Datenbank wurde vollständig veröffentlicht, aber ihr temporäres Staging-Verzeichnis konnte nicht bereinigt werden."
                ) from exc
            raise LifecycleError("Das temporäre BACH-Datenbank-Staging konnte nicht bereinigt werden.") from exc
    return published


def _publish_empty_bach_worker_registry(
    workspace: Path, staging_dir: Path, runtime_env: dict[str, str],
) -> tuple[Path, Path] | None:
    """Prepare BACH's private registry without enrolling repositories or tasks."""
    home = _workspace_owned_path(workspace, workspace / "state" / "home", "BACH-Profil")
    if any(runtime_env.get(key) != str(home) for key in ("HOME", "USERPROFILE")):
        raise LifecycleError("Die BACH-Repo-Registry ist nicht an das isolierte Profil gebunden.")
    directory = _workspace_owned_path(workspace, home / ".bach", "BACH-Repo-Registry")
    registry = _workspace_owned_path(workspace, directory / "worker_repo_registry.v1.json", "BACH-Repo-Registry")
    if registry.exists():
        return None
    try:
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            if os.name == "nt":
                _restrict_to_current_user_windows(directory)
        _workspace_owned_path(workspace, registry, "BACH-Repo-Registry")
        info = directory.stat()
        if not stat.S_ISDIR(info.st_mode) or (
            os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.getuid())
        ):
            raise LifecycleError("Das lokale Verzeichnis der BACH-Repo-Registry ist nicht eigentümergeschützt.")
        staged = staging_dir / registry.name
        _write_json_private(staged, {"schema": "bach.worker-repo-registry.v1", "repositories": {}, "tasks": {}})
        try:
            os.link(staged, registry)
        except FileExistsError:
            return None
    except OSError as exc:
        raise LifecycleError("Die leere BACH-Repo-Registry konnte nicht ohne Überschreiben angelegt werden.") from exc
    return staged, registry


def _workspace_owned_path(workspace_root: Path, path: Path, label: str) -> Path:
    """Reject BACH state paths that escape or redirect away from its workspace."""
    workspace_root = Path(workspace_root).resolve(strict=True)
    path = Path(path)
    resolved = path.resolve(strict=False)
    try:
        resolved.relative_to(workspace_root)
    except ValueError as exc:
        raise LifecycleError(f"Der BACH-Pfad für {label} liegt außerhalb des isolierten Workspace.") from exc
    if os.path.normcase(str(resolved)) != os.path.normcase(str(path)):
        raise LifecycleError(f"Der BACH-Pfad für {label} enthält einen Link oder eine Umleitung.")
    return resolved


def _publish_bach_module_catalog(workspace: Path, catalog: dict[str, Any]) -> Path:
    """Atomically publish the selected public catalog inside BACH's workspace root."""
    workspace_path = Path(workspace)
    if not workspace_path.is_absolute():
        workspace_path = TOOLS_DIR.parent / workspace_path
    try:
        workspace_root = workspace_path.resolve(strict=True)
    except OSError as exc:
        raise LifecycleError("Der ausdrücklich angegebene OCEAN-Workspace fehlt.") from exc
    if not workspace_root.is_dir():
        raise LifecycleError("Der ausdrücklich angegebene OCEAN-Workspace ist kein Verzeichnis.")
    state_root = _workspace_owned_path(workspace_root, workspace_root / "state", "BACH state")
    catalog_root = _workspace_owned_path(workspace_root, state_root / "data" / "catalog", "BACH catalog")
    module_root = _workspace_owned_path(workspace_root, catalog_root / ".MODULES", "BACH module catalog")
    module_root.mkdir(parents=True, exist_ok=True)
    _workspace_owned_path(workspace_root, module_root, "BACH module catalog")
    destination = _workspace_owned_path(
        workspace_root, module_root / "modules.catalog.json", "BACH module catalog file",
    )
    _write_json_atomic(destination, catalog)
    _workspace_owned_path(workspace_root, destination, "BACH module catalog file")
    return destination


def _run_transaction_with_catalog_capture(
    *,
    modules_catalog: Path,
    transaction_options: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Resolve from one captured catalog snapshot and return its source data and digest."""
    selected_path = Path(modules_catalog)
    if not selected_path.is_absolute():
        # run_transaction executes the CLI from the Open Ocean project root.
        selected_path = TOOLS_DIR.parent / selected_path
    try:
        _raw, parsed, source_digest = capture_selected_catalog(selected_path)
        staged_bytes = transaction_catalog_bytes(parsed, selected_path)
    except CatalogHandoffError as exc:
        raise LifecycleError(f"Der ausgewählte Modulkatalog ist nicht sicher übergebbar: {exc}") from exc

    # Keep the transaction's existing no-workspace-writes guarantee for a failed preflight.
    try:
        with tempfile.TemporaryDirectory(prefix=".ocean-catalog-capture-") as temporary_dir:
            transaction_catalog = Path(temporary_dir) / "modules.catalog.json"
            transaction_catalog.write_bytes(staged_bytes)
            transaction = run_transaction(
                **{**transaction_options, "modules_catalog": transaction_catalog},
            )
            if transaction_catalog.read_bytes() != staged_bytes:
                raise LifecycleError("Die erfasste Modulkatalog-Kopie änderte sich während der Transaktion.")
    except OSError as exc:
        raise LifecycleError("Die erfasste Modulkatalog-Kopie konnte nicht verarbeitet werden.") from exc
    return transaction, parsed, source_digest


def _validate_bach_dependencies(python_executable: Path, workspace: Path, runtime_env: dict[str, str]) -> None:
    """Fail before launch if the isolated BACH interpreter lacks its web-server dependencies."""
    try:
        proc = subprocess.run(
            [str(python_executable), "-c", "import fastapi, httpx, uvicorn"],
            cwd=workspace,
            env=_child_environment({"inherit_env": False, "env": runtime_env}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LifecycleError("Der isolierte BACH-Python-Interpreter ist nicht ausführbar.") from exc
    if proc.returncode != 0:
        diagnostic = (proc.stderr.strip() or proc.stdout.strip() or "Importprüfung fehlgeschlagen")[:1000]
        raise LifecycleError(
            "BACH kann nicht starten: der deklarierte Workspace-Python benötigt installierte, "
            f"geprüfte FastAPI-/HTTPX-/Uvicorn-Abhängigkeiten ({diagnostic})."
        )


def _runtime_spec_for_provider(
    provider: RuntimeProvider,
    components: list[dict[str, Any]],
    workspace: Path,
    manifest_path: Path,
    host: str,
    port: int,
    *,
    fetch_receipts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if provider.id == "ellmos-core":
        return _ellmos_core_runtime_spec(provider, components, workspace, manifest_path, host, port)
    if provider.id == "bach":
        return _bach_runtime_spec(
            provider, components, workspace, manifest_path, host, port, fetch_receipts=fetch_receipts,
        )
    raise LifecycleError(f"Für runtime.host {provider.id!r} ist noch kein OCEAN-Laufzeitadapter registriert.")


def _read_json(path: Path, *, missing: dict[str, Any] | None = None) -> dict[str, Any]:
    for attempt in range(JSON_READ_ATTEMPTS):
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            break
        except PermissionError as exc:
            if attempt == JSON_READ_ATTEMPTS - 1:
                raise LifecycleError(
                    f"Lokaler OCEAN-Status ist nicht lesbar: {path}: {exc}", exit_code=3
                ) from exc
            # Atomic state replacement can briefly deny a concurrent reader on Windows.
            # Retry only that transient condition; all other read/JSON failures stay closed.
            time.sleep(JSON_READ_RETRY_SECONDS)
        except (OSError, json.JSONDecodeError) as exc:
            if missing is not None and isinstance(exc, FileNotFoundError):
                return missing
            raise LifecycleError(
                f"Lokaler OCEAN-Status ist nicht lesbar: {path}: {exc}", exit_code=3
            ) from exc
    if not isinstance(value, dict):
        raise LifecycleError(f"Lokaler OCEAN-Status ist kein JSON-Objekt: {path}", exit_code=3)
    return value


def _read_json_snapshot(path: Path) -> tuple[dict[str, Any], bytes]:
    """Read JSON and the exact bytes that its consumers will bind to."""
    for attempt in range(JSON_READ_ATTEMPTS):
        try:
            raw = path.read_bytes()
            value = json.loads(raw.decode("utf-8"))
            break
        except PermissionError as exc:
            if attempt == JSON_READ_ATTEMPTS - 1:
                raise LifecycleError(
                    f"Lokaler OCEAN-Status ist nicht lesbar: {path}: {exc}", exit_code=3
                ) from exc
            time.sleep(JSON_READ_RETRY_SECONDS)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise LifecycleError(
                f"Lokaler OCEAN-Status ist nicht lesbar: {path}: {exc}", exit_code=3
            ) from exc
    if not isinstance(value, dict):
        raise LifecycleError(f"Lokaler OCEAN-Status ist kein JSON-Objekt: {path}", exit_code=3)
    return value, raw


def _control_request(state: dict[str, Any], action: str, timeout: float = 2.0) -> dict[str, Any]:
    control = state.get("control") or {}
    host, port, token = control.get("host"), control.get("port"), control.get("token")
    if host != "127.0.0.1" or not isinstance(port, int) or not isinstance(token, str):
        raise LifecycleError("Runtime-Status enthält keinen gültigen lokalen Kontrollkanal.", exit_code=3)
    method = "POST" if action == "stop" else "GET"
    request = urllib.request.Request(
        f"http://{host}:{port}/{action}",
        method=method,
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except (OSError, urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError) as exc:
        raise LifecycleError(f"Authentifizierter OCEAN-Kontrollkanal nicht erreichbar: {exc}", exit_code=3) from exc


def _health(health_url: str, timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(health_url, timeout=timeout) as response:
            return response.status == 200
    except (OSError, urllib.error.URLError, urllib.error.HTTPError, http.client.HTTPException):
        return False


def _tcp_endpoint_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _runtime_endpoint_open(state: dict[str, Any]) -> bool:
    try:
        parsed = urlsplit(str(state.get("runtime_url") or ""))
        host, port = parsed.hostname, parsed.port
    except ValueError as exc:
        raise LifecycleError("Runtime-Status enthält keinen gültigen öffentlichen Endpunkt.", exit_code=3) from exc
    if host not in {"127.0.0.1", "localhost"} or port is None:
        raise LifecycleError("Runtime-Status enthält keinen gültigen lokalen öffentlichen Endpunkt.", exit_code=3)
    return _tcp_endpoint_open(host, port)


def _assert_runtime_start_available(workspace: Path, *, host: str, port: int) -> None:
    """Fail before composition writes when this sandbox cannot start safely.

    ``up`` runs this once before the transaction and ``start_runtime`` repeats it
    immediately before spawning. The second check closes the race in which a port
    becomes occupied while Resolve/Verify/Fetch/Activate is running.
    """
    if host not in {"127.0.0.1", "localhost"}:
        raise LifecycleError("OCEAN Full Dev bindet in diesem Bauabschnitt ausschließlich an Loopback.")
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise LifecycleError(f"Ungültiger OCEAN-Port: {port}", exit_code=2)

    state_path = workspace / RUNTIME_STATE
    if state_path.exists():
        existing = _read_json(state_path)
        if existing.get("status") == "running":
            try:
                if _control_request(existing, "status").get("status") == "running":
                    raise LifecycleError("In dieser Sandbox läuft bereits eine OCEAN-Laufzeit.")
            except LifecycleError as exc:
                if "läuft bereits" in str(exc):
                    raise
                # A stop that just landed can still look "busy" for a beat
                # (socket teardown in flight, OS scheduling under load) even
                # though the runtime is already gone -- a single snapshot
                # reading right after a control-channel failure isn't proof
                # of a live process, only of a moment in time. Re-check a few
                # times before treating it as a real blocker
                # (T-20260903-224229063: this exact race left a dead runtime
                # looking "busy" long enough to refuse a legitimate restart).
                still_busy = True
                for attempt in range(5):
                    still_busy = (
                        _health(str(existing.get("health_url") or ""))
                        or _runtime_endpoint_open(existing)
                        or _tcp_endpoint_open(host, port)
                    )
                    if not still_busy or attempt == 4:
                        break
                    time.sleep(0.3)
                if still_busy:
                    raise LifecycleError(
                        "Vorhandener Runtime-Status ist nicht kontrollierbar, aber der Runtime-Port ist belegt; "
                        "kein zweiter Prozess wird gestartet."
                    ) from exc
    if _tcp_endpoint_open(host, port):
        raise LifecycleError(
            f"Der angeforderte OCEAN-Port {host}:{port} ist bereits belegt; Start abgebrochen."
        )


@contextlib.contextmanager
def _start_lock(workspace: Path):
    """Exclusive, OS-held start lock for one workspace.

    Two direct lifecycle invocations could both pass the empty-state preflight
    before either supervisor wrote ``ocean.runtime.json`` and end up with two
    supervisors on one sandbox. The lock closes that window: it is taken before
    the preflight and held until the runtime state is green or the start failed.
    It is a byte-range/flock lock on an open handle, so the OS drops it when the
    holder dies -- a crashed starter never leaves a stale lock behind.
    """
    workspace.mkdir(parents=True, exist_ok=True)
    handle = (workspace / START_LOCK).open("a+b")
    try:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise LifecycleError(
                "In dieser Sandbox läuft bereits ein OCEAN-Start; kein zweiter Prozess wird gestartet."
            ) from exc
        yield
    finally:
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass  # closing the handle releases the lock anyway
        handle.close()


DEFAULT_HEALTH_TIMEOUT = 60.0
"""How long start_runtime() waits for a green health status before giving up
and tearing the child back down. Was 20.0 -- too tight for a real Python
interpreter start (imports, DB init, uvicorn boot) on a host doing anything
else at the same time: an `up --apply` on a laptop already running two other
agent processes plus pytest missed a 20s window and destroyed a runtime that
`ocean.py start` then brought up cleanly moments later on the identical,
unchanged install (T-20260903-224229063). 60s is a deliberate, overridable
default (--health-timeout), not a silent bump -- a process that is truly
dead fails fast regardless (see the `status == "stopped"` break below), so a
generous ceiling only matters for the genuinely-just-slow case this exists
to stop misdiagnosing as broken."""


def start_runtime(
    provider: RuntimeProvider,
    components: list[dict[str, Any]],
    workspace: Path,
    manifest_path: Path,
    *,
    host: str,
    port: int,
    startup_timeout: float = DEFAULT_HEALTH_TIMEOUT,
    install_binding: dict[str, Any] | None = None,
    fetch_receipts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Spawn the supervisor under the workspace start lock (see ``_start_lock``)."""
    # A non-positive or non-finite startup_timeout (0, negative, NaN, +-inf)
    # makes `deadline = time.monotonic() + startup_timeout` already-past (or,
    # for inf, never-past) before the poll loop's first iteration -- the loop
    # then never runs even once, so it never attempts the stop-and-report
    # path either. The supervisor is spawned unconditionally before that loop
    # starts, so the result was a live orphaned process while the caller was
    # told the start failed (T-20260903-224229063 Blocker 1). Reject here,
    # before the lock is even taken and nothing has been started yet, rather
    # than adding a cleanup path in the timeout branch.
    if not (math.isfinite(startup_timeout) and startup_timeout > 0):
        raise LifecycleError(
            f"--health-timeout muss eine positive, endliche Zahl sein, nicht {startup_timeout!r}.",
            exit_code=2,
        )
    with _start_lock(workspace):
        return _start_runtime_locked(
            provider,
            components,
            workspace,
            manifest_path,
            host=host,
            port=port,
            startup_timeout=startup_timeout,
            install_binding=install_binding,
            fetch_receipts=fetch_receipts,
        )


def _terminate_supervisor(supervisor: subprocess.Popen) -> None:
    """End a supervisor whose start did not succeed, best effort.

    POSIX spawns get their own session (see the spawn below), so signalling the group
    reaches the supervisor without touching the caller. The supervisor owns a separate
    fenced runtime-child group and performs its bounded cleanup before exiting. On
    Windows the new process group isolates the supervisor for Ctrl-Break; recursive
    descendant containment still depends on the host job-object gate.
    """
    if supervisor.poll() is not None:
        return
    try:
        if os.name == "nt":
            supervisor.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(os.getpgid(supervisor.pid), signal.SIGTERM)
    except (OSError, ValueError):
        pass
    try:
        supervisor.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(OSError):
        supervisor.kill()
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        supervisor.wait(timeout=10)


def _start_runtime_locked(
    provider: RuntimeProvider,
    components: list[dict[str, Any]],
    workspace: Path,
    manifest_path: Path,
    *,
    host: str,
    port: int,
    startup_timeout: float = DEFAULT_HEALTH_TIMEOUT,
    install_binding: dict[str, Any] | None = None,
    fetch_receipts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    _assert_runtime_start_available(workspace, host=host, port=port)
    state_path = workspace / RUNTIME_STATE

    launch = _runtime_spec_for_provider(
        provider, components, workspace, manifest_path, host, port, fetch_receipts=fetch_receipts,
    )
    token = secrets.token_urlsafe(32)
    spec = {
        "schema": "ellmos.open-ocean-runtime-spec.v1",
        "instance_id": str(uuid.uuid4()),
        **launch,
        "bind": launch.get("bind", {"host": host, "port": port}),
        "state_path": str(state_path.resolve(strict=False)),
        "log_path": str((workspace / "logs" / "runtime.log").resolve(strict=False)),
    }
    if install_binding is not None:
        spec["install_binding"] = install_binding
    # The bearer token used to be written into the spec file too, but nothing
    # else ever reads it from there -- only the supervisor we are about to
    # spawn, and only once, right after start. Handing it over as an env var
    # to that direct child means the control-channel secret never touches
    # disk at all here (T-20260903-113508213 Blocker 1). ELLMOS_CORE_SECRET_KEY
    # (inside `launch["env"]`) stays in the file: a later, independent
    # `ocean user add` invocation reads it back from RUNTIME_SPEC with no
    # process relationship to this one to inherit an env var from.
    spec_path = workspace / RUNTIME_SPEC
    _write_json_private(spec_path, spec)
    supervisor_log = workspace / "logs" / "supervisor.log"
    supervisor_log.parent.mkdir(parents=True, exist_ok=True)
    creationflags = 0
    # The supervisor outlives this call by design, so it must not share our process
    # group. On Windows CREATE_NEW_PROCESS_GROUP already does that; POSIX had no
    # counterpart, which left the supervisor in the caller's group -- and a caller
    # that then cleans up with os.killpg(os.getpgid(supervisor)) signals ITSELF.
    # That is what ended the macOS CI job with exit 143 (T-20260913-243123928).
    start_new_session = os.name != "nt"
    if os.name == "nt":
        creationflags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    supervisor_env = os.environ.copy()
    supervisor_env["OCEAN_RUNTIME_TOKEN"] = token
    with supervisor_log.open("ab", buffering=0) as log_handle:
        supervisor = subprocess.Popen(
            [sys.executable, str(SUPERVISOR_CLI), "--spec", str(spec_path)],
            cwd=TOOLS_DIR.parent,
            env=supervisor_env,
            stdin=subprocess.DEVNULL,
            stdout=log_handle,
            stderr=log_handle,
            creationflags=creationflags,
            start_new_session=start_new_session,
        )
    deadline = time.monotonic() + startup_timeout
    runtime_state: dict[str, Any] | None = None
    started = False
    try:
        while time.monotonic() < deadline:
            if state_path.is_file():
                runtime_state = _read_json(state_path)
                if runtime_state.get("instance_id") != spec["instance_id"]:
                    time.sleep(0.1)
                    continue
                try:
                    control = _control_request(runtime_state, "status", timeout=0.5)
                except LifecycleError:
                    control = {}
                if control.get("status") == "running" and _health(launch["health_url"], timeout=0.5):
                    started = True
                    return runtime_state
                if runtime_state.get("status") == "stopped":
                    break
            time.sleep(0.1)
        if runtime_state and runtime_state.get("status") == "running":
            try:
                _control_request(runtime_state, "stop")
            except LifecycleError:
                pass
    finally:
        # Whoever starts a child ends it. The graceful stop above only applies once the
        # supervisor has written its state file -- with a short --health-timeout it never
        # gets that far, and before T-20260913-243123928 the failing start simply walked
        # away from a live supervisor (visible in CI as an orphan with ppid=1). The
        # finally also covers an unexpected error inside the loop, which would leak the
        # same way.
        if not started:
            _terminate_supervisor(supervisor)
    runtime_log = workspace / "logs" / "runtime.log"
    try:
        runtime_log_size = runtime_log.stat().st_size
    except OSError:
        runtime_log_size = 0
    # A completely silent runtime.log after `startup_timeout` (child never got
    # to its first line of output) is a materially different situation from
    # one that is actively logging -- distinguishes "not even initializing"
    # from "slow, but making progress" (T-20260903-224229063).
    child_diagnosis = (
        f"{runtime_log} ist leer (Kindprozess kam nicht bis zur ersten Log-Zeile)"
        if runtime_log_size == 0
        else f"siehe {runtime_log}"
    )
    raise LifecycleError(
        f"OCEAN-Laufzeit erreichte innerhalb von {startup_timeout:g}s keinen grünen Health-Status; "
        f"{child_diagnosis}; Supervisor-Log: {supervisor_log}."
    )


def _assert_composition_complete(plan: dict[str, Any], workspace: Path) -> None:
    """Fail before starting a runtime whose required components are missing.

    ``lifecycle_plan`` already computes ``readiness.required_components_missing``
    and ``readiness.full_composition``, but until T-20260830-639732633 nobody
    read them on the ``up`` path: ``up_from_paths`` returned the readiness block
    and started the runtime regardless. A failed provider fetch therefore left
    the operator with a runtime that reports "running" while the composition is
    incomplete -- the defect had to be found by reading the report afterwards.

    The composition and the install state are written before this gate on
    purpose: the artefacts and the report stay available for diagnosis, only the
    runtime is withheld.
    """
    readiness = plan.get("readiness") or {}
    missing = list(readiness.get("required_components_missing") or [])
    if not missing:
        return
    raise LifecycleError(
        "Komposition unvollständig -- Laufzeit wurde NICHT gestartet. "
        f"Nicht aufgelöste Pflichtkomponenten ({len(missing)}): {', '.join(missing)}. "
        f"Installationsstand und Bericht liegen in {workspace / INSTALL_STATE}; "
        "nach dem Beheben startet 'ocean start --workspace <dir>' die Laufzeit."
    )


def select_usecases_component(components: list[dict[str, Any]], workspace: Path) -> dict[str, Any] | None:
    """The one composed ellmos-tests module the GUI bridge may read usecases from, or None.

    Exactly one entry may carry that catalog id (of any kind: a second or malformed candidate means no binding), and it
    must be the composed ``module:ellmos-tests`` whose final path is its own folder below ``<workspace>/modules``.
    """
    candidates = [item for item in components if isinstance(item, dict)
                  and isinstance(item.get("detail"), dict) and item["detail"].get("catalog_id") == "ellmos-tests"]
    if len(candidates) != 1:
        return None
    try:
        bound_module_dir(candidates[0], "ellmos-tests", workspace / "modules")
    except ValueError:
        return None
    return candidates[0]


def _validated_host_lock_cache(lock_cache: Path | None) -> Path | None:
    """Validate explicit host configuration without discovering or reading a feed."""
    if lock_cache is not None and (not isinstance(lock_cache, Path) or not lock_cache.is_absolute()):
        raise LifecycleError("Lock-Cache benötigt einen ausdrücklich angegebenen absoluten Hostpfad.", exit_code=3)
    return lock_cache


def build_bridge_config(plan_paths: dict[str, str], components: list[dict[str, Any]], workspace: Path,
                        policy_registry: Path | None, *, lock_cache: Path | None = None) -> dict[str, Any]:
    """Private host configuration: fixed plan paths and explicitly bound read providers."""
    lock_cache = _validated_host_lock_cache(lock_cache)
    bridge_config: dict[str, Any] = {"schema": "ellmos.open-ocean.gui-bridge.v1", "plan_paths": plan_paths}
    if lock_cache is not None:
        bridge_config["lock_cache"] = str(lock_cache)
    policy_components = [item for item in components if item.get("kind") == "module"
                         and (item.get("detail") or {}).get("catalog_id") == "policy-registry"]
    if policy_registry is not None and len(policy_components) == 1:
        bridge_config.update({"policy_registry": str(policy_registry), "policy_component": policy_components[0]})
    usecases_component = select_usecases_component(components, workspace)
    if usecases_component is not None:
        bridge_config["usecases_component"] = usecases_component
    return bridge_config


def up_from_paths(
    *,
    bundles_root: Path,
    system_manifest: Path,
    modules_catalog: Path,
    skills_registry: Path,
    workspace: Path,
    component_bindings: Path | None = None,
    source_pins: Path = DEFAULT_SOURCE_PINS,
    host: str,
    port: int,
    health_timeout: float = DEFAULT_HEALTH_TIMEOUT,
    gui_archive: Path | None = None,
    gui_source_commit: str | None = None,
    gui_archive_sha256: str | None = None,
    policy_registry: Path | None = None,
    lock_cache: Path | None = None,
    desktop_package_identity: dict[str, str] | None = None,
) -> dict[str, Any]:
    lock_cache = _validated_host_lock_cache(lock_cache)
    if lock_cache is not None and gui_archive is None:
        raise LifecycleError("Lock-Cache-Bindung benötigt ein gemeinsames GUI-Release.", exit_code=3)
    _assert_runtime_start_available(workspace, host=host, port=port)
    transaction, selected_catalog, selected_catalog_sha256 = _run_transaction_with_catalog_capture(
        modules_catalog=modules_catalog,
        transaction_options={
            "bundles_root": bundles_root,
            "system_manifest": system_manifest,
            "skills_registry": skills_registry,
            "workspace": workspace,
            "component_bindings": component_bindings,
            "source_pins": source_pins,
            "apply": True,
            "gui_archive": gui_archive,
            "gui_source_commit": gui_source_commit,
            "gui_archive_sha256": gui_archive_sha256,
        },
    )
    plan = lifecycle_plan(transaction)
    provider = select_runtime_provider(transaction["components"])
    manifest_path, lock_path = write_runtime_projection(workspace, transaction)
    install = {
        "schema": "ellmos.open-ocean-install-state.v1",
        "recorded_at": _now(),
        "workspace": str(workspace.resolve(strict=False)),
        "binding": new_install_binding(),
        "runtime_launch": {"host": host, "port": port},
        "plan": plan,
        "projection": {"manifest": str(manifest_path), "lock": str(lock_path)},
    }
    if desktop_package_identity is not None:
        if (
            desktop_package_identity.get("schema") != "ellmos.ocean-desktop-package.v1"
            or not re.fullmatch(r"[0-9a-f]{64}", desktop_package_identity.get("fingerprint", ""))
        ):
            raise LifecycleError("Die Ocean-Desktop-Paketidentität ist ungültig.", exit_code=3)
        install["desktop_package"] = dict(desktop_package_identity)
    _write_json_atomic(workspace / INSTALL_STATE, install)
    install_bytes = (workspace / INSTALL_STATE).read_bytes()
    runtime_binding = binding_for_runtime(install, install_bytes, workspace)
    if gui_archive:
        # Local host configuration, never part of the portable GUI distribution.
        plan_paths = {"bundles_root": str(bundles_root), "system_manifest": str(system_manifest),
                      "modules_catalog": str(modules_catalog), "skills_registry": str(skills_registry),
                      "source_pins": str(source_pins)}
        if component_bindings is not None:
            plan_paths["component_bindings"] = str(component_bindings)
        bridge_config = build_bridge_config(
            plan_paths, transaction["components"], workspace, policy_registry, lock_cache=lock_cache,
        )
        _write_json_private(workspace / "ocean.gui-bridge.json", bridge_config)
    _assert_composition_complete(plan, workspace)
    if provider.id == "bach":
        try:
            public_catalog = public_catalog_snapshot(selected_catalog, selected_catalog_sha256)
        except CatalogHandoffError as exc:
            raise LifecycleError(f"Der ausgewählte Modulkatalog ist nicht sicher übergebbar: {exc}") from exc
        _publish_bach_module_catalog(workspace, public_catalog)
    runtime_state = start_runtime(
        provider,
        transaction["components"],
        workspace,
        manifest_path,
        host=host,
        port=port,
        startup_timeout=health_timeout,
        install_binding=runtime_binding,
        fetch_receipts=transaction.get("fetch"),
    )
    return {
        "schema": "ellmos.open-ocean-lifecycle-up.v1",
        "composition": plan["composition"],
        "readiness": plan["readiness"],
        "runtime": {
            "id": provider.id,
            "status": runtime_state["status"],
            "url": runtime_state["runtime_url"],
            "instance_id": runtime_state["instance_id"],
            "health": "ok",
        },
        "workspace": str(workspace.resolve(strict=False)),
    }


def start_installed_runtime(
    workspace: Path,
    *,
    host: str | None = None,
    port: int | None = None,
    health_timeout: float = DEFAULT_HEALTH_TIMEOUT,
) -> dict[str, Any]:
    """Start a verified installed snapshot without consulting live recipe authority."""
    return _start_installed_runtime_impl(workspace, host=host, port=port, health_timeout=health_timeout)


def _start_installed_runtime_locked(
    workspace: Path,
    *,
    host: str | None = None,
    port: int | None = None,
    health_timeout: float = DEFAULT_HEALTH_TIMEOUT,
) -> dict[str, Any]:
    """Start an installed snapshot while the caller owns ``_start_lock``."""
    return _start_installed_runtime_impl(
        workspace, host=host, port=port, health_timeout=health_timeout, _lock_owned=True,
    )


def _start_installed_runtime_impl(
    workspace: Path,
    *,
    host: str | None = None,
    port: int | None = None,
    health_timeout: float = DEFAULT_HEALTH_TIMEOUT,
    _lock_owned: bool = False,
) -> dict[str, Any]:
    """Shared start logic; update transactions may already hold the workspace lock."""
    install_path = workspace / INSTALL_STATE
    install, install_bytes = _read_json_snapshot(install_path)
    if install.get("schema") != "ellmos.open-ocean-install-state.v1":
        raise LifecycleError("Die Sandbox enthält keinen unterstützten OCEAN-Installationsstand.", exit_code=3)
    plan = install.get("plan") or {}
    transaction = plan.get("transaction") or {}
    components = transaction.get("components")
    if not isinstance(components, list):
        raise LifecycleError("Der installierte OCEAN-Stand enthält keine Komponentenauflösung.", exit_code=3)

    install_binding = binding_for_runtime(install, install_bytes, workspace)
    runtime_launch = install.get("runtime_launch")
    readiness = plan.get("readiness") or {}
    # An initial start can fail before the supervisor writes a runtime spec.
    # Reuse the saved endpoint only from a complete, locally bound installation.
    recovery_spec = None
    if (
        install_binding is not None
        and isinstance(runtime_launch, dict)
        and readiness.get("full_composition") is True
        and not readiness.get("required_components_missing")
    ):
        recovery_spec = {"bind": runtime_launch}
    previous_spec = _read_json(workspace / RUNTIME_SPEC, missing=recovery_spec)
    previous_env = previous_spec.get("env") or {}
    bind = previous_spec.get("bind") if isinstance(previous_spec.get("bind"), dict) else {}
    selected_host = host or str(bind.get("host") or previous_env.get("ELLMOS_CORE_HOST") or "127.0.0.1")
    raw_port = port if port is not None else (bind.get("port") or previous_env.get("ELLMOS_CORE_PORT"))
    try:
        selected_port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise LifecycleError("Die installierte Runtime enthält keinen gültigen Port.", exit_code=3) from exc
    if not 1 <= selected_port <= 65535:
        raise LifecycleError(f"Ungültiger OCEAN-Port: {selected_port}", exit_code=2)

    live = status_for_workspace(workspace)
    if live["runtime"]["control"] == "running" and live["runtime"]["health"] == "ok":
        current_url = str(live["runtime"].get("url") or "")
        expected_base = f"http://{selected_host}:{selected_port}"
        if not current_url.startswith(expected_base):
            raise LifecycleError(
                "OCEAN läuft bereits an einem anderen Endpunkt; vor einem Portwechsel zuerst 'ocean down' ausführen."
            )
        return {
            "schema": "ellmos.open-ocean-lifecycle-start.v1",
            "runtime": {
                "id": live["runtime"]["id"],
                "status": "running",
                "url": current_url,
                "health": "ok",
            },
            "workspace": str(workspace.resolve(strict=False)),
            "reused": True,
        }

    provider = select_runtime_provider(components)
    manifest_path = workspace / "sovereign.manifest.json"
    if not manifest_path.is_file():
        raise LifecycleError(f"Installierte Runtime-Projektion fehlt: {manifest_path}", exit_code=3)
    starter = _start_runtime_locked if _lock_owned else start_runtime
    runtime_state = starter(
        provider,
        components,
        workspace,
        manifest_path,
        host=selected_host,
        port=selected_port,
        startup_timeout=health_timeout,
        install_binding=install_binding,
        fetch_receipts=transaction.get("fetch"),
    )
    return {
        "schema": "ellmos.open-ocean-lifecycle-start.v1",
        "runtime": {
            "id": provider.id,
            "status": runtime_state["status"],
            "url": runtime_state["runtime_url"],
            "instance_id": runtime_state["instance_id"],
            "health": "ok",
        },
        "workspace": str(workspace.resolve(strict=False)),
        "reused": False,
    }


def status_for_workspace(workspace: Path) -> dict[str, Any]:
    install = _read_json(workspace / INSTALL_STATE)
    runtime = _read_json(workspace / RUNTIME_STATE, missing={})
    control_status = "stopped"
    if runtime.get("status") == "running":
        try:
            control_status = str(_control_request(runtime, "status").get("status", "unavailable"))
        except LifecycleError:
            control_status = "unavailable"
    health = "ok" if control_status == "running" and _health(str(runtime.get("health_url"))) else "unavailable"
    return {
        "schema": "ellmos.open-ocean-lifecycle-status.v1",
        "runtime": {
            "id": runtime.get("runtime_id"),
            "control": control_status,
            "health": health,
            "url": runtime.get("runtime_url"),
        },
        "composition": install["plan"]["composition"],
        "readiness": install["plan"]["readiness"],
        "workspace": str(workspace.resolve(strict=False)),
    }


def down_for_workspace(workspace: Path) -> dict[str, Any]:
    state_path = workspace / RUNTIME_STATE
    runtime = _read_json(state_path)
    if runtime.get("status") != "running":
        return {"schema": "ellmos.open-ocean-lifecycle-down.v1", "stopped": False, "already_stopped": True}
    try:
        result: Any = _control_request(runtime, "stop")
    except LifecycleError as exc:
        # The supervisor terminates the child and answers /stop before it
        # exits and writes the final "stopped" state -- a slow/loaded client
        # can lose that HTTP response even though the stop itself landed.
        # Don't fail closed on the lost reply alone; fall through to the same
        # state-file poll a confirmed response already uses below
        # (T-20260903-224229063 Fall 1: a real stop was reported as a
        # failure, leaving a stale "running" state behind).
        result = str(exc)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        current = _read_json(state_path)
        if current.get("status") == "stopped":
            return {
                "schema": "ellmos.open-ocean-lifecycle-down.v1",
                "stopped": True,
                "runtime_id": current.get("runtime_id"),
            }
        time.sleep(0.05)
    # State file never flipped either -- one more direct signal before
    # failing closed: a listening socket that is truly gone refuses new
    # connections immediately, so a closed port means stopped regardless of
    # what the (possibly stale) state file still says. Correct it so status/
    # a later start don't keep trusting the stale "running" flag.
    if not _runtime_endpoint_open(runtime):
        _write_json_atomic(state_path, {**runtime, "status": "stopped"})
        return {
            "schema": "ellmos.open-ocean-lifecycle-down.v1",
            "stopped": True,
            "runtime_id": runtime.get("runtime_id"),
        }
    raise LifecycleError(f"Runtime meldete Stop, Statusdatei blieb aber aktiv: {result}")


def user_add_for_workspace(
    workspace: Path,
    *,
    username: str,
    email: str,
    role: str,
    password: str,
) -> dict[str, Any]:
    """Delegate local user creation to the selected runtime over stdin."""
    username, email = username.strip(), email.strip()
    if not username or not email:
        raise LifecycleError("Benutzername und E-Mail-Adresse dürfen nicht leer sein.", exit_code=2)
    if role not in {"admin", "user"}:
        raise LifecycleError(f"Unbekannte Rolle: {role!r}", exit_code=2)
    if not password:
        raise LifecycleError("Das Passwort darf nicht leer sein.", exit_code=2)

    live = status_for_workspace(workspace)
    if live["runtime"]["control"] != "running" or live["runtime"]["health"] != "ok":
        raise LifecycleError("Benutzer können nur für eine aktive, gesunde OCEAN-Laufzeit angelegt werden.")
    spec = _read_json(workspace / RUNTIME_SPEC)
    runtime_id = str(spec.get("runtime_id") or "")
    runtime_env = spec.get("env") or {}
    if not runtime_id or not isinstance(runtime_env, dict):
        raise LifecycleError("Runtime-Spezifikation enthält keinen nutzbaren Benutzeradapter.", exit_code=3)

    command = [
        sys.executable,
        str(RUNTIME_USER_CLI),
        "--runtime-id", runtime_id,
        "--username", username,
        "--email", email,
        "--role", role,
    ]
    env = os.environ.copy()
    env.update({str(key): str(value) for key, value in runtime_env.items()})
    proc = subprocess.run(
        command,
        cwd=str(spec.get("cwd") or workspace),
        env=env,
        input=password + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "user creation failed without output"
        raise LifecycleError(
            f"Runtime-Benutzer konnte nicht angelegt werden (Exit {proc.returncode}): {detail}",
            exit_code=proc.returncode,
        )
    return {
        "schema": "ellmos.open-ocean-user-add.v1",
        "runtime_id": runtime_id,
        "username": username,
        "role": role,
        "created": True,
    }
