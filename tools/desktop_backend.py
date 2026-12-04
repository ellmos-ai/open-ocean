"""Own the bundled Windows Ocean runtime for the lifetime of the desktop application.

The native desktop shell opens this packaged entry point with a private workspace
and holds its stdin pipe. It consumes one readiness message from stdout.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import socket
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

SCHEMA = "ellmos.ocean-desktop-runtime.v1"
RESOURCE_SCHEMA = "ellmos.ocean-desktop-resources.v1"
INPUT_FILES = (
    "bindings.template.json",
    "gui.zip",
    "modules.template.json",
    "skills/registry/components.json",
    "source-pins.json",
    "system.json",
)
HEALTH_TIMEOUT = 120.0


class DesktopRuntimeError(RuntimeError):
    """An installed desktop runtime could not be safely started or stopped."""


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _package_path(root: Path, relative_path: str) -> Path:
    path = (root / relative_path).resolve(strict=True)
    if not path.is_relative_to(root) or path == root:
        raise DesktopRuntimeError(f"Paketressource liegt außerhalb der Installation: {relative_path}.")
    return path


def _configure_environment(resources: Path, state: Path) -> Path:
    """Give child processes only the package Git and per-user scratch configuration."""
    git = _package_path(resources, "git/cmd/git.exe")
    windows = Path(os.environ["SYSTEMROOT"])
    environment = {
        key: os.environ[key]
        for key in ("SYSTEMROOT", "WINDIR", "USERNAME", "USERDOMAIN", "COMSPEC")
        if key in os.environ
    }
    folders = {
        "HOME": state / "profile",
        "USERPROFILE": state / "profile",
        "APPDATA": state / "profile" / "AppData" / "Roaming",
        "LOCALAPPDATA": state / "profile" / "AppData" / "Local",
        "TEMP": state / "temp",
        "TMP": state / "temp",
    }
    config = state / "package.gitconfig"
    for path in (*folders.values(), config):
        if path.resolve(strict=False) != path:
            raise DesktopRuntimeError("Lokaler Ocean-Datenpfad darf nicht umgeleitet sein.")
    for path in set(folders.values()):
        path.mkdir(parents=True, exist_ok=True)
    environment.update({key: str(path) for key, path in folders.items()})
    environment.update({
        "PATH": os.pathsep.join(map(str, (git.parent, windows / "System32", windows))),
        "PATHEXT": ".EXE;.COM;.CMD;.BAT",
        "GIT_CONFIG_GLOBAL": str(config),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
    })
    os.environ.clear()
    os.environ.update(environment)
    return git


def _git(git: Path, cwd: Path, *args: str) -> str:
    outcome = subprocess.run(
        [str(git), "-C", str(cwd), *args],
        stdin=subprocess.DEVNULL, capture_output=True, check=False, encoding="utf-8",
        errors="replace", timeout=35,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if outcome.returncode:
        raise DesktopRuntimeError(f"Paketquelle konnte nicht geprüft oder vorbereitet werden ({args[0]}).")
    return outcome.stdout.strip()


def _prepare_package(resources: Path, state: Path, git: Path) -> dict:
    from tools.ocean_lifecycle import _read_json

    composition = _package_path(resources, "composition")
    index = _read_json(_package_path(composition, "desktop-runtime.json"))
    if index.get("schema") != RESOURCE_SCHEMA:
        raise DesktopRuntimeError("Das installierte Ocean-Paket enthält keinen unterstützten Ressourcenindex.")
    input_hashes = index.get("input_sha256")
    if not isinstance(input_hashes, dict) or set(input_hashes) != set(INPUT_FILES):
        raise DesktopRuntimeError("Der Ressourcenindex enthält keine vollständige Prüfsummenliste.")
    for name in INPUT_FILES:
        if _sha256(_package_path(composition, name)) != input_hashes[name]:
            raise DesktopRuntimeError(f"Prüfsumme der Ocean-Paketressource weicht ab: {name}.")

    ocean_repo = _package_path(resources, "ocean")
    recipe = _package_path(composition, "recipe")
    bach = _package_path(composition, "bach")
    if any(_git(git, repo, "rev-parse", "HEAD") != index.get(name)
           for repo, name in ((ocean_repo, "ocean_commit"), (recipe, "recipe_commit"),
                              (bach, "bach_commit"))):
        raise DesktopRuntimeError("Eine Ocean-Paketquelle weicht vom Ressourcenindex ab.")

    catalog = _read_json(composition / "modules.template.json")
    bindings = _read_json(composition / "bindings.template.json")
    entries = catalog.get("modules")
    rows = {item["id"]: item for item in entries} if isinstance(entries, list) else {}
    if not isinstance(entries, list) or len(rows) != len(entries):
        raise DesktopRuntimeError("Der Modulkatalog des Ocean-Pakets enthält doppelte oder fehlende Einträge.")
    bach_source = rows["bach"]["source_of_truth"]
    bach_binding = bindings["bindings"]["module:bach"]
    if (
        bach_source.get("repository") != "bundled-source:bach"
        or bach_binding.get("repository") != "bundled-source:bach"
        or bach_binding.get("commit") != index["bach_commit"]
        or rows["bach"].get("commit_sha") != index["bach_commit"]
    ):
        raise DesktopRuntimeError("Der BACH-Modulkatalog stimmt nicht mit der gelieferten Bindung überein.")
    bach_source["repository"] = bach.as_uri()
    bach_binding["repository"] = bach.as_uri()
    bindings.pop("content_hash", None)
    canonical = json.dumps(bindings, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    bindings["content_hash"] = hashlib.sha256(canonical).hexdigest()
    package_identity = {
        "schema": "ellmos.ocean-desktop-package.v1",
        "fingerprint": hashlib.sha256(
            json.dumps(index, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
    }

    local_gitconfig = state / "package.gitconfig"
    if local_gitconfig.resolve(strict=False) != local_gitconfig:
        raise DesktopRuntimeError("Der Ocean-Paket-Gitpfad darf nicht umgeleitet sein.")
    local_gitconfig.write_text("", encoding="utf-8")
    mirrors = index.get("public_module_pins")
    if not isinstance(mirrors, dict) or not mirrors:
        raise DesktopRuntimeError("Der Ressourcenindex enthält keine lokalen Modulquellen.")
    for module_id, sha in mirrors.items():
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", module_id):
            raise DesktopRuntimeError("Ungültige Modulkennung im Paketindex.")
        mirror = _package_path(composition, f"module-mirrors/{module_id}")
        row = rows[module_id]
        if _git(git, mirror, "rev-parse", "HEAD") != sha or row.get("commit_sha") != sha:
            raise DesktopRuntimeError(f"Modulquelle und Paketindex weichen ab: {module_id}.")
        remote = row["source_of_truth"]["repository"]
        origin = urlsplit(remote)
        if (
            origin.scheme != "https" or origin.netloc != "github.com" or origin.query or origin.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", origin.path)
        ):
            raise DesktopRuntimeError(f"Ungültige öffentliche Modulquelle: {module_id}.")
        _git(git, state, "config", "--file", str(local_gitconfig), "--add",
             f"url.{mirror.as_uri()}.insteadOf", remote)

    catalog_path = state / "modules.catalog.json"
    bindings_path = state / "component-bindings.json"
    for path, content in ((catalog_path, catalog), (bindings_path, bindings)):
        if path.resolve(strict=False) != path:
            raise DesktopRuntimeError("Die lokale Ocean-Komposition darf nicht umgeleitet sein.")
        path.write_text(json.dumps(content, ensure_ascii=False) + "\n", encoding="utf-8")
    # The GUI source commit is independently checked by the existing archive
    # verifier and matched to BACH's pinned kit manifest during up.
    return {
        "bundles_root": recipe,
        "system_manifest": composition / "system.json",
        "modules_catalog": catalog_path,
        "skills_registry": composition / "skills" / "registry" / "components.json",
        "component_bindings": bindings_path,
        "source_pins": composition / "source-pins.json",
        "gui_archive": composition / "gui.zip",
        "gui_source_commit": index["gui_source_commit"],
        "gui_archive_sha256": input_hashes["gui.zip"],
        "desktop_package_identity": package_identity,
    }


def _compose_update_candidate(
    *, resources: Path, candidate_workspace: Path, candidate_profile: Path,
    options: dict[str, Any], package_identity: dict[str, str],
) -> None:
    """Apply and verify a package into a private workspace without starting BACH."""
    from tools import ocean_lifecycle as lifecycle

    candidate_workspace.mkdir(parents=True, exist_ok=False)
    identity = options.get("desktop_package_identity")
    if identity != package_identity:
        raise DesktopRuntimeError("Ocean-Paketidentität änderte sich während der Kandidatenprüfung.")
    transaction_options = {
        "bundles_root": options["bundles_root"],
        "system_manifest": options["system_manifest"],
        "skills_registry": options["skills_registry"],
        "workspace": candidate_workspace,
        "component_bindings": options["component_bindings"],
        "source_pins": options["source_pins"],
        "apply": True,
        "gui_archive": options["gui_archive"],
        "gui_source_commit": options["gui_source_commit"],
        "gui_archive_sha256": options["gui_archive_sha256"],
    }
    transaction, selected_catalog, catalog_hash = lifecycle._run_transaction_with_catalog_capture(
        modules_catalog=options["modules_catalog"], transaction_options=transaction_options,
    )
    plan = lifecycle.lifecycle_plan(transaction)
    lifecycle._assert_composition_complete(plan, candidate_workspace)
    lifecycle.select_runtime_provider(transaction["components"])
    manifest_path, lock_path = lifecycle.write_runtime_projection(candidate_workspace, transaction)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    install = {
        "schema": "ellmos.open-ocean-install-state.v1",
        "recorded_at": lifecycle._now(),
        "workspace": str(candidate_workspace.resolve(strict=True)),
        "binding": lifecycle.new_install_binding(),
        "runtime_launch": {"host": "127.0.0.1", "port": port},
        "plan": plan,
        "projection": {"manifest": str(manifest_path), "lock": str(lock_path)},
        "desktop_package": package_identity,
    }
    plan_paths = {
        key: str(options[key]) for key in
        ("bundles_root", "system_manifest", "modules_catalog", "skills_registry", "source_pins")
    }
    plan_paths["component_bindings"] = str(options["component_bindings"])
    bridge = lifecycle.build_bridge_config(plan_paths, transaction["components"], candidate_workspace, None)
    lifecycle._write_json_private(candidate_workspace / "ocean.gui-bridge.json", bridge)
    catalog = lifecycle.public_catalog_snapshot(selected_catalog, catalog_hash)
    lifecycle._publish_bach_module_catalog(candidate_workspace, catalog)
    lifecycle._write_json_atomic(candidate_workspace / "ocean.install.json", install)


def _stop_owned_runtime(workspace: Path, instance_id: str) -> None:
    from tools.ocean_lifecycle import RUNTIME_STATE, _read_json, _start_lock, down_for_workspace

    with _start_lock(workspace):
        state = _read_json(workspace / RUNTIME_STATE)
        if state.get("instance_id") != instance_id:
            raise DesktopRuntimeError("Die Desktop-App darf eine fremde Ocean-Instanz nicht beenden.")
        if state.get("status") != "stopped" and not down_for_workspace(workspace).get("stopped"):
            raise DesktopRuntimeError("Die eigene Ocean-Instanz konnte nicht bestätigt beendet werden.")


def _parent_has_exited() -> bool:
    """Check the desktop-owned Windows pipe without reading from Git's stdin."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    pipe = msvcrt.get_osfhandle(sys.stdin.fileno())
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    file_type = kernel.GetFileType
    file_type.argtypes = [wintypes.HANDLE]
    file_type.restype = wintypes.DWORD
    if file_type(pipe) != 3:  # FILE_TYPE_PIPE
        return True

    peek = kernel.PeekNamedPipe
    peek.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPDWORD, wintypes.LPDWORD, wintypes.LPDWORD,
    ]
    peek.restype = wintypes.BOOL
    if peek(pipe, None, 0, None, None, None):
        return False
    error = ctypes.get_last_error()
    if error in {109, 232, 233}:  # broken pipe, no data, or pipe disconnected
        return True
    raise ctypes.WinError(error)


def _serve(workspace: Path, resources: Path, parent_closed: Callable[[], bool]) -> None:
    if parent_closed():
        return
    if resources != Path(__file__).resolve().parent:
        raise DesktopRuntimeError("Ocean wurde außerhalb seiner installierten Paketressourcen gestartet.")
    if Path(sys.executable).resolve(strict=True) != _package_path(resources, "python/python.exe"):
        raise DesktopRuntimeError("Ocean benötigt seinen mitgelieferten Python-Interpreter.")
    if workspace == resources or workspace.is_relative_to(resources):
        raise DesktopRuntimeError("Ocean benötigt einen eigenen lokalen Benutzerdatenordner.")
    workspace.parent.mkdir(parents=True, exist_ok=True)
    state = workspace.with_name(workspace.name + "-desktop")
    if state.resolve(strict=False) != state:
        raise DesktopRuntimeError("Der lokale Ocean-Desktop-Datenpfad darf nicht umgeleitet sein.")
    # Ocean computes legacy home-based defaults during import. Give it the
    # package profile before any of those defaults are evaluated.
    git = _configure_environment(resources, state)
    from tools import desktop_update, ocean_lifecycle as lifecycle
    INSTALL_STATE = lifecycle.INSTALL_STATE
    start_installed_runtime = lifecycle.start_installed_runtime
    up_from_paths = lifecycle.up_from_paths

    reply_stream = sys.stdout
    instance_id = None
    with lifecycle._start_lock(state):
        try:
            with contextlib.redirect_stdout(sys.stderr):
                if parent_closed():
                    return
                if (state / desktop_update.JOURNAL_NAME).is_file():
                    desktop_update.recover_interrupted_update(workspace)
                if (workspace / INSTALL_STATE).is_file():
                    old_install, old_receipt = lifecycle._read_json_snapshot(workspace / INSTALL_STATE)
                    old_receipt_sha = hashlib.sha256(old_receipt).hexdigest()
                    desktop_update.validate_existing_owner(workspace, old_receipt_sha)
                    update_root = Path(tempfile.mkdtemp(prefix=".ocean-update-", dir=workspace.parent))
                    candidate_workspace = update_root / "workspace"
                    candidate_profile = update_root / "profile"
                    try:
                        candidate_git = _configure_environment(resources, candidate_profile)
                        options = _prepare_package(resources, candidate_profile, candidate_git)
                        package_identity = options.pop("desktop_package_identity")
                        installed_identity = old_install.get("desktop_package")
                        if installed_identity == package_identity:
                            _configure_environment(resources, state)
                            result = start_installed_runtime(
                                workspace, host="127.0.0.1", health_timeout=HEALTH_TIMEOUT,
                            )
                        else:
                            _compose_update_candidate(
                                resources=resources, candidate_workspace=candidate_workspace,
                                candidate_profile=candidate_profile, options=options,
                                package_identity=package_identity,
                            )
                            if parent_closed():
                                raise DesktopRuntimeError(
                                    "Die Desktop-App wurde während der Paketprüfung geschlossen."
                                )
                            _configure_environment(resources, state)

                            def start_old_after_rollback() -> dict[str, Any]:
                                return lifecycle._start_installed_runtime_locked(
                                    workspace, host="127.0.0.1", health_timeout=HEALTH_TIMEOUT,
                                )

                            result = desktop_update.promote_staged_generation(
                                workspace=workspace,
                                candidate_workspace=candidate_workspace,
                                profile=state,
                                candidate_profile=candidate_profile,
                                expected_previous_receipt_sha256=old_receipt_sha,
                                start_previous_after_rollback=start_old_after_rollback,
                                parent_closed=parent_closed,
                                health_timeout=HEALTH_TIMEOUT,
                            )
                            if result.get("closed"):
                                return
                            if result.get("update_rolled_back"):
                                print("Ocean-Desktop: Paketupdate wurde zurückgerollt; alter Stand läuft.",
                                      file=sys.stderr, flush=True)
                        if result.get("reused") is not False:
                            raise DesktopRuntimeError("Dieser Ocean-Workspace läuft bereits außerhalb der Desktop-App.")
                    except (DesktopRuntimeError, desktop_update.DesktopUpdateError, RuntimeError, OSError, ValueError,
                            KeyError, TypeError, subprocess.SubprocessError) as update_error:
                        if parent_closed():
                            return
                        _configure_environment(resources, state)
                        # A package-preflight error has not modified the active generation.
                        # Promotion errors fail closed because their journal may require recovery.
                        if (state / desktop_update.JOURNAL_NAME).exists():
                            raise DesktopRuntimeError(f"Ocean-Update benötigt Recovery: {update_error}") from update_error
                        desktop_update.validate_existing_owner(workspace, old_receipt_sha)
                        print(f"Ocean-Desktop: Paketupdate nicht möglich; nutze den vorhandenen Stand: {update_error}",
                              file=sys.stderr, flush=True)
                        result = start_installed_runtime(
                            workspace, host="127.0.0.1", health_timeout=HEALTH_TIMEOUT,
                        )
                    finally:
                        _configure_environment(resources, state)
                        if update_root.exists() and not (state / desktop_update.JOURNAL_NAME).exists():
                            if update_root.is_symlink() or update_root.parent.resolve(strict=True) != workspace.parent:
                                raise DesktopRuntimeError("Ocean-Update-Stagingpfad ist umgeleitet.")
                            shutil.rmtree(update_root)
                else:
                    options = _prepare_package(resources, state, git)
                    if parent_closed():
                        return
                    with socket.socket() as reservation:
                        reservation.bind(("127.0.0.1", 0))
                        port = reservation.getsockname()[1]
                    result = up_from_paths(
                        workspace=workspace, host="127.0.0.1", port=port,
                        health_timeout=HEALTH_TIMEOUT, **options,
                    )
                runtime = result["runtime"]
                instance_id = runtime["instance_id"]
                origin = runtime["url"]
                parsed = urlsplit(origin)
                if (
                    runtime.get("status") != "running" or runtime.get("health") != "ok"
                    or parsed.scheme != "http" or parsed.netloc != f"127.0.0.1:{parsed.port}"
                    or not parsed.port or parsed.path or parsed.query or parsed.fragment
                ):
                    raise DesktopRuntimeError("Ocean hat keine eigene erreichbare Loopback-Instanz gemeldet.")
            if not parent_closed():
                print(json.dumps({"schema": SCHEMA, "status": "ready", "origin": origin}),
                      file=reply_stream, flush=True)
                # Wait after startup, so the parent pipe cannot overlap
                # with launching a Git or runtime subprocess.
                while os.read(sys.stdin.fileno(), 4096):
                    pass
        finally:
            if instance_id is not None:
                with contextlib.redirect_stdout(sys.stderr):
                    _stop_owned_runtime(workspace, instance_id)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Startet die lokale Laufzeit der Ocean-Desktop-App.")
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--resources", type=Path, required=True)
    args = parser.parse_args()
    try:
        if not args.workspace.is_absolute() or not args.resources.is_absolute():
            raise DesktopRuntimeError("Ocean-Desktop-Pfade müssen absolut sein.")
        workspace = args.workspace.resolve(strict=False)
        if workspace != args.workspace:
            raise DesktopRuntimeError("Der Ocean-Workspace darf nicht umgeleitet sein.")
        _serve(workspace, args.resources.resolve(strict=True), _parent_has_exited)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"Ocean-Desktop-Laufzeit: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
