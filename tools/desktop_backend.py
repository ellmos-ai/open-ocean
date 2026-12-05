"""Own the bundled Windows Ocean runtime for the lifetime of the desktop application.

The native desktop shell opens this packaged entry point with a private workspace
and holds its stdin pipe. It consumes one readiness message from stdout.
"""
from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import json
import os
import re
import socket
import shutil
import subprocess
import sys
import tempfile
import stat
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
ERROR_INSUFFICIENT_BUFFER = 122
APPMODEL_ERROR_NO_PACKAGE = 15700
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


class DesktopRuntimeError(RuntimeError):
    """An installed desktop runtime could not be safely started or stopped."""


def _read_current_package_path(get_package_path: Callable[..., int]) -> Path | None:
    """Read the OS package identity for this process; never infer it from a path."""
    length = ctypes.c_uint32(0)
    status = int(get_package_path(ctypes.byref(length), None))
    if status == APPMODEL_ERROR_NO_PACKAGE:
        return None
    if status != ERROR_INSUFFICIENT_BUFFER or length.value < 2:
        raise DesktopRuntimeError("Der Windows-App-Paketpfad konnte nicht sicher gelesen werden.")
    value = ctypes.create_unicode_buffer(length.value)
    status = int(get_package_path(ctypes.byref(length), value))
    if status != 0 or not value.value:
        raise DesktopRuntimeError("Der Windows-App-Paketpfad konnte nicht sicher gelesen werden.")
    return Path(value.value)


def _current_package_root() -> Path | None:
    """Return the package root only when Windows identifies this process as packaged."""
    if os.name != "nt":
        return None
    try:
        get_package_path = ctypes.WinDLL("kernel32", use_last_error=True).GetCurrentPackagePath
        get_package_path.argtypes = [ctypes.POINTER(ctypes.c_uint32), ctypes.c_wchar_p]
        get_package_path.restype = ctypes.c_long
    except (AttributeError, OSError) as exc:
        raise DesktopRuntimeError("Die Windows-App-Paketidentität konnte nicht geprüft werden.") from exc
    return _read_current_package_path(get_package_path)


def _desktop_package_identity(index: dict[str, Any], package_root: Path | None) -> dict[str, str]:
    identity = index if package_root is None else {
        "resource_index": index,
        "msix_package_root": str(package_root.resolve(strict=True)),
    }
    fingerprint = hashlib.sha256(
        json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"schema": "ellmos.ocean-desktop-package.v1", "fingerprint": fingerprint}


def _is_reparse_point(path: Path) -> bool:
    metadata = path.lstat()
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT
    )


def _package_child(package_root: Path, relative_path: str) -> Path:
    """Resolve one MSIX child and reject redirects in every component."""
    root = Path(package_root)
    relative = Path(relative_path)
    if not root.is_absolute() or relative.is_absolute() or ".." in relative.parts:
        raise DesktopRuntimeError("Der MSIX-Paketpfad enthält eine ungültige relative Ressource.")
    try:
        cursor = root
        components = [cursor]
        for part in relative.parts:
            cursor = cursor / part
            components.append(cursor)
        for component in components:
            if _is_reparse_point(component):
                raise DesktopRuntimeError("Eine MSIX-Paketressource ist umgeleitet.")
        target = (root / relative).resolve(strict=True)
        resolved_root = root.resolve(strict=True)
    except OSError as exc:
        raise DesktopRuntimeError("Eine MSIX-Paketressource fehlt oder ist nicht lesbar.") from exc
    try:
        target.relative_to(resolved_root)
    except ValueError as exc:
        raise DesktopRuntimeError("Eine MSIX-Paketressource liegt außerhalb des Pakets.") from exc
    return target


def _assert_package_tree_has_no_reparse_points(root: Path) -> None:
    """Reject links and reparse points anywhere in a Git repository shipped in MSIX."""
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    metadata = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(metadata.st_mode) or getattr(
                        metadata, "st_file_attributes", 0
                    ) & FILE_ATTRIBUTE_REPARSE_POINT:
                        raise DesktopRuntimeError("Ein MSIX-Git-Repository enthält eine Umleitung.")
                    if stat.S_ISDIR(metadata.st_mode):
                        pending.append(Path(entry.path))
        except OSError as exc:
            raise DesktopRuntimeError("Ein MSIX-Git-Repository ist nicht vollständig lesbar.") from exc


def _msix_git_repositories(
    resources: Path, package_root: Path | None, relative_repositories: list[str],
) -> list[Path]:
    """Validate the precise MSIX resource root and return only package-owned Git roots."""
    if package_root is None:
        return []
    package_root = Path(package_root)
    resources = Path(resources)
    expected_resources = _package_child(package_root, "ocean-runtime")
    try:
        relative_resources = resources.absolute().relative_to(package_root.absolute())
        actual_resources = _package_child(package_root, str(relative_resources))
        if not resources.is_dir() or not os.path.samefile(expected_resources, actual_resources):
            raise DesktopRuntimeError("Der MSIX-Paketpfad stimmt nicht mit Ocean-Ressourcen überein.")
    except ValueError as exc:
        raise DesktopRuntimeError("Der MSIX-Paketpfad liegt außerhalb des erwarteten Pakets.") from exc
    except OSError as exc:
        raise DesktopRuntimeError("Der MSIX-Paketpfad konnte nicht sicher verglichen werden.") from exc

    repositories = []
    for relative in relative_repositories:
        if not relative or Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise DesktopRuntimeError("Der MSIX-Paketindex enthält einen ungültigen Git-Pfad.")
        repo = _package_child(package_root, f"ocean-runtime/{relative}")
        git_dir = _package_child(package_root, f"ocean-runtime/{relative}/.git")
        if not repo.is_dir() or not git_dir.is_dir():
            raise DesktopRuntimeError("Ein MSIX-Git-Repository fehlt oder ist unvollständig.")
        _assert_package_tree_has_no_reparse_points(repo)
        if git_dir.resolve(strict=True) != git_dir:
            raise DesktopRuntimeError("Das Git-Verzeichnis im MSIX-Paket ist umgeleitet.")
        objects = git_dir / "objects"
        pack_dir = objects / "pack"
        for redirected_store in (objects / "info" / "alternates", objects / "info" / "http-alternates"):
            if redirected_store.exists():
                raise DesktopRuntimeError("Ein MSIX-Git-Repository verwendet einen externen Objektspeicher.")
        if pack_dir.exists() and any(pack_dir.glob("*.promisor")):
            raise DesktopRuntimeError("Ein MSIX-Git-Repository verwendet unvollständige Promisor-Objekte.")
        repositories.append(repo)
    if len({str(repo).casefold() for repo in repositories}) != len(repositories):
        raise DesktopRuntimeError("Der MSIX-Paketindex enthält doppelte Git-Repositorypfade.")
    return repositories


def _reset_package_gitconfig(
    *, git: Path, resources: Path, state: Path, package_root: Path | None,
    relative_repositories: list[str],
) -> tuple[Path, list[Path]]:
    """Rebuild the private config and allowlist exact repositories only for this MSIX process."""
    config = state / "package.gitconfig"
    if config.resolve(strict=False) != config or config.is_symlink():
        raise DesktopRuntimeError("Der Ocean-Paket-Gitpfad darf nicht umgeleitet sein.")
    repositories = _msix_git_repositories(resources, package_root, relative_repositories)
    config.write_text("", encoding="utf-8")
    for repo in repositories:
        _git(git, state, "config", "--file", str(config), "--add", "safe.directory", str(repo))
    if repositories:
        recorded = _git(git, state, "config", "--file", str(config), "--get-all", "safe.directory").splitlines()
        expected = [str(repo) for repo in repositories]
        if recorded != expected:
            raise DesktopRuntimeError("Die MSIX-Git-Allowlist stimmt nicht mit den geprüften Repositories überein.")
    return config, repositories


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()  # hashlib.file_digest needs Python 3.11; we support 3.10
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
    package_root = _current_package_root()
    package_identity = _desktop_package_identity(index, package_root)

    mirrors = index.get("public_module_pins")
    if not isinstance(mirrors, dict) or not mirrors:
        raise DesktopRuntimeError("Der Ressourcenindex enthält keine lokalen Modulquellen.")
    mirror_entries = []
    for module_id, sha in mirrors.items():
        if not isinstance(module_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", module_id):
            raise DesktopRuntimeError("Ungültige Modulkennung im Paketindex.")
        if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
            raise DesktopRuntimeError(f"Ungültiger Commit-Pin im Paketindex: {module_id}.")
        row = rows.get(module_id)
        if not isinstance(row, dict) or row.get("commit_sha") != sha:
            raise DesktopRuntimeError(f"Modulquelle und Paketindex weichen ab: {module_id}.")
        mirror = _package_path(composition, f"module-mirrors/{module_id}")
        source = row.get("source_of_truth")
        remote = source.get("repository") if isinstance(source, dict) else None
        origin = urlsplit(remote) if isinstance(remote, str) else None
        if (
            origin is None or origin.scheme != "https" or origin.netloc != "github.com"
            or origin.query or origin.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", origin.path)
        ):
            raise DesktopRuntimeError(f"Ungültige öffentliche Modulquelle: {module_id}.")
        mirror_entries.append((module_id, sha, mirror, remote))

    source_entries = [
        (ocean_repo, index.get("ocean_commit")),
        (recipe, index.get("recipe_commit")),
        (bach, index.get("bach_commit")),
        *((mirror, sha) for _, sha, mirror, _ in mirror_entries),
    ]
    if any(not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha)
           for _, sha in source_entries):
        raise DesktopRuntimeError("Der Ressourcenindex enthält einen ungültigen Quell-Pin.")
    relative_repositories = [
        "ocean", "composition/recipe", "composition/bach",
        *(f"composition/module-mirrors/{module_id}" for module_id, _, _, _ in mirror_entries),
    ]
    local_gitconfig, _ = _reset_package_gitconfig(
        git=git, resources=resources, state=state, package_root=package_root,
        relative_repositories=relative_repositories,
    )
    if any(_git(git, repo, "rev-parse", "HEAD") != sha for repo, sha in source_entries):
        raise DesktopRuntimeError("Eine Ocean-Paketquelle weicht vom Ressourcenindex ab.")

    for _, _, mirror, remote in mirror_entries:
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
    *, candidate_workspace: Path, options: dict[str, Any],
) -> None:
    """Apply and verify a package into a private workspace without starting BACH."""
    from tools import ocean_lifecycle as lifecycle

    candidate_workspace.mkdir(parents=True, exist_ok=False)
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
        "desktop_package": options["desktop_package_identity"],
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
                        package_identity = options["desktop_package_identity"]
                        installed_identity = old_install.get("desktop_package")
                        if installed_identity == package_identity:
                            _configure_environment(resources, state)
                            result = start_installed_runtime(
                                workspace, host="127.0.0.1", health_timeout=HEALTH_TIMEOUT,
                            )
                        else:
                            _compose_update_candidate(
                                candidate_workspace=candidate_workspace, options=options,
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
