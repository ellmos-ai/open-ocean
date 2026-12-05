"""Journaled promotion of a fully composed desktop runtime generation.

This module deliberately accepts a separately composed candidate workspace. It
does not fetch or trust package inputs itself; desktop_backend owns that step.
The active workspace is changed only while its lifecycle start lock is held.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path
from typing import Any, Callable

JOURNAL_SCHEMA = "ellmos.ocean-desktop-update-transaction.v1"
JOURNAL_NAME = ".desktop-update-transaction.json"
_WORKSPACE_FILES = (
    "ocean.install.json",
    "sovereign.manifest.json",
    "sovereign.lock.json",
    "ocean.gui-bridge.json",
    "ocean-dev.activation-log.json",
)
_PROFILE_FILES = ("package.gitconfig", "modules.catalog.json", "component-bindings.json")
_RUNTIME_FILES = ("ocean.runtime.json", "ocean.runtime-spec.json")
_CATALOG_REL = Path("state/data/catalog/.MODULES/modules.catalog.json")
_GENERATION_HISTORY = ".previous-generations"


class DesktopUpdateError(RuntimeError):
    """A packaged generation could not be promoted or safely recovered."""


def validate_existing_owner(workspace: Path, expected_receipt_sha256: str) -> None:
    """Prove that a prior install belongs here and is stopped before staging work."""
    from tools import ocean_lifecycle as lifecycle
    from tools.install_binding import binding_for_runtime

    workspace = workspace.resolve(strict=True)
    install, raw = _read_json_snapshot(workspace / lifecycle.INSTALL_STATE)
    if hashlib.sha256(raw).hexdigest() != expected_receipt_sha256:
        raise DesktopUpdateError("Der aktive Installationsbeleg änderte sich vor dem Update.")
    if binding_for_runtime(install, raw, workspace) is None:
        raise DesktopUpdateError("Die vorhandene Installation gehört nicht nachweislich diesem Host-Workspace.")
    runtime = lifecycle._read_json(workspace / lifecycle.RUNTIME_STATE, missing={})
    if runtime and runtime.get("status") != "stopped":
        raise DesktopUpdateError("Ein vorhandener Runtime-Owner ist aktiv oder nicht nachweislich gestoppt.")
    if runtime and lifecycle._runtime_endpoint_open(runtime):
        raise DesktopUpdateError("Der gespeicherte Runtime-Endpunkt ist aktiv; Paketupdate abgebrochen.")
    launch = install.get("runtime_launch")
    if isinstance(launch, dict):
        host, port = launch.get("host"), launch.get("port")
        if host in {"127.0.0.1", "localhost"} and isinstance(port, int):
            if lifecycle._tcp_endpoint_open(host, port):
                raise DesktopUpdateError("Der Installationsendpunkt ist belegt; Eigentümer nicht verifiziert.")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()  # hashlib.file_digest needs Python 3.11; we support 3.10
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    payload = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    with temporary.open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def _read_json_snapshot(path: Path) -> tuple[dict[str, Any], bytes]:
    raw = path.read_bytes()
    value = json.loads(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise DesktopUpdateError(f"Update-Metadaten sind kein JSON-Objekt: {path.name}")
    return value, raw


def _physical_directory(path: Path, *, must_exist: bool) -> Path:
    if path.is_symlink():
        raise DesktopUpdateError(f"Update-Pfad ist umgeleitet: {path}")
    try:
        resolved = path.resolve(strict=must_exist)
    except OSError as exc:
        raise DesktopUpdateError(f"Update-Pfad ist nicht lesbar: {path}") from exc
    if resolved != path.absolute():
        raise DesktopUpdateError(f"Update-Pfad ist nicht physisch kanonisch: {path}")
    if must_exist and not path.is_dir():
        raise DesktopUpdateError(f"Update-Pfad ist kein Verzeichnis: {path}")
    return resolved


def _safe_tree(root: Path) -> None:
    """Reject redirects and special files before copying or replacing user state."""
    _physical_directory(root, must_exist=True)
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise DesktopUpdateError(f"Update-Baum enthält einen umgeleiteten oder speziellen Pfad: {path}")


def _copy_state_snapshot(source: Path, destination: Path) -> None:
    if source.exists():
        _safe_tree(source)
        shutil.copytree(source, destination, copy_function=shutil.copy2)
    else:
        destination.mkdir(parents=True)


def _tree_sha256(root: Path) -> str | None:
    if not root.exists():
        return None
    _safe_tree(root)
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        if path.is_dir():
            digest.update(b"D\0" + relative + b"\0")
        else:
            digest.update(b"F\0" + relative + b"\0" + bytes.fromhex(_sha256(path)))
    return digest.hexdigest()


def _assert_runtime_stopped(
    workspace: Path,
    expected_receipt_sha256: str | set[str],
    *, known_launches: tuple[dict[str, Any], ...] = (),
) -> None:
    """Require lifecycle acknowledgement and a fresh closed-endpoint readback."""
    from tools import ocean_lifecycle as lifecycle
    from tools.install_binding import runtime_binding_matches
    install_path = workspace / lifecycle.INSTALL_STATE
    accepted = {expected_receipt_sha256} if isinstance(expected_receipt_sha256, str) else expected_receipt_sha256
    install = None
    raw = None
    if install_path.is_file():
        install, raw = _read_json_snapshot(install_path)
        if hashlib.sha256(raw).hexdigest() not in accepted:
            raise DesktopUpdateError("Der Runtime-Beleg änderte sich vor dem Stop-Nachweis.")
    runtime = lifecycle._read_json(workspace / lifecycle.RUNTIME_STATE, missing={})
    if runtime.get("status") == "running":
        if install is None or raw is None or not runtime_binding_matches(install, raw, runtime, workspace):
            raise DesktopUpdateError("Eine nicht gebundene Runtime ist aktiv; Generation bleibt unangetastet.")
        stopped = lifecycle.down_for_workspace(workspace)
        if not isinstance(stopped, dict) or stopped.get("stopped") is not True:
            raise DesktopUpdateError("Ocean bestätigte den Runtime-Stop nicht; Generation bleibt erhalten.")
        runtime = lifecycle._read_json(workspace / lifecycle.RUNTIME_STATE, missing={})
    if runtime and runtime.get("status") != "stopped":
        raise DesktopUpdateError("Runtime-Status ist nach Stop nicht nachweislich gestoppt.")
    if runtime:
        try:
            if lifecycle._runtime_endpoint_open(runtime):
                raise DesktopUpdateError("Runtime-Endpunkt antwortet nach Stop weiterhin.")
        except lifecycle.LifecycleError as exc:
            raise DesktopUpdateError("Runtime-Endpunkt lässt sich nach Stop nicht verifizieren.") from exc
    launches = list(known_launches)
    if isinstance(install, dict) and isinstance(install.get("runtime_launch"), dict):
        launches.append(install["runtime_launch"])
    for launch in launches:
        host, port = launch.get("host"), launch.get("port")
        if host in {"127.0.0.1", "localhost"} and isinstance(port, int):
            if lifecycle._tcp_endpoint_open(host, port):
                raise DesktopUpdateError("Installationsendpunkt ist nach Stop weiterhin geöffnet.")


def _retain_previous_generation(
    *, backup: Path, profile: Path, stage_root: Path, journal: dict[str, Any], journal_path: Path,
) -> None:
    """Keep the replaced generation with a verifiable manifest instead of discarding unknown local content."""
    history = profile / _GENERATION_HISTORY
    history.mkdir(exist_ok=True)
    if history.is_symlink() or history.resolve(strict=True) != history.absolute():
        raise DesktopUpdateError("Vorversionsarchiv ist umgeleitet.")
    retained = history / f"generation-{uuid.uuid4().hex}"
    if retained.exists() or retained.is_symlink():
        raise DesktopUpdateError("Vorversionsziel ist bereits belegt.")
    entries = []
    for path in sorted(backup.iterdir(), key=lambda item: item.name):
        if path.name == "previous-generation.json":
            continue
        digest = _tree_sha256(path) if path.is_dir() else _sha256(path)
        entries.append({"name": path.name, "sha256": digest, "kind": "directory" if path.is_dir() else "file"})
    descriptor = {
        "schema": "ellmos.ocean-desktop-previous-generation.v1",
        "workspace": journal["workspace"],
        "replaced_by_receipt_sha256": journal["candidate_receipt_sha256"],
        "previous_receipt_sha256": journal["old_receipt_sha256"],
        "entries": entries,
    }
    _write_json_atomic(backup / "previous-generation.json", descriptor)
    journal["phase"] = "committed-retaining"
    journal["retained_generation_path"] = str(retained)
    journal["original_backup_name"] = backup.name
    _save_journal(journal_path, journal)
    os.replace(backup, retained)
    journal["backup_root"] = str(retained)
    journal["phase"] = "archived"
    _save_journal(journal_path, journal)
    _verify_retained_generation(retained, journal)
    if stage_root.exists():
        _cleanup_owned(stage_root, stage_root.parent)
    journal_path.unlink(missing_ok=True)


def _verify_retained_generation(path: Path, expected: dict[str, Any]) -> None:
    if path.is_symlink() or not path.is_dir():
        raise DesktopUpdateError("Gesicherte Vorversion fehlt oder ist umgeleitet.")
    descriptor, _raw = _read_json_snapshot(path / "previous-generation.json")
    if descriptor.get("schema") != "ellmos.ocean-desktop-previous-generation.v1":
        raise DesktopUpdateError("Vorversionsarchiv hat kein gültiges Manifest.")
    for entry in descriptor.get("entries", []):
        child = path / str(entry.get("name", ""))
        if child.parent != path or child.is_symlink() or not child.exists():
            raise DesktopUpdateError("Vorversionsarchiv enthält einen fehlenden oder umgeleiteten Eintrag.")
        actual = _tree_sha256(child) if child.is_dir() else _sha256(child)
        if actual != entry.get("sha256"):
            raise DesktopUpdateError("Vorversionsarchiv stimmt nicht mit seinem Integritätsmanifest überein.")
    if expected.get("old_receipt_sha256") != descriptor.get("previous_receipt_sha256"):
        raise DesktopUpdateError("Vorversionsjournal und Archivmanifest widersprechen sich.")


def _restore_state_snapshot(active_state: Path, snapshot: Path, *, was_present: bool) -> None:
    if not was_present:
        if active_state.exists():
            if active_state.is_symlink():
                raise DesktopUpdateError("Der BACH-state-Pfad wurde während des Updates umgeleitet.")
            shutil.rmtree(active_state)
        return
    _safe_tree(snapshot)
    active_state.mkdir(parents=True, exist_ok=True)
    _physical_directory(active_state, must_exist=True)
    snapshot_files = {item.relative_to(snapshot) for item in snapshot.rglob("*") if item.is_file()}
    snapshot_dirs = {item.relative_to(snapshot) for item in snapshot.rglob("*") if item.is_dir()}
    if active_state.exists():
        for item in sorted(active_state.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            relative = item.relative_to(active_state)
            if item.is_symlink():
                item.unlink()
            elif item.is_file() and relative not in snapshot_files:
                item.unlink()
            elif item.is_dir() and relative not in snapshot_dirs:
                item.rmdir()
    for relative in sorted(snapshot_dirs, key=lambda p: len(p.parts)):
        destination = active_state / relative
        destination.mkdir(parents=True, exist_ok=True)
    for relative in snapshot_files:
        source = snapshot / relative
        destination = active_state / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink() or (destination.exists() and not destination.is_file()):
            if destination.is_dir() and not destination.is_symlink():
                shutil.rmtree(destination)
            else:
                destination.unlink()
        if destination.is_file():
            if _sha256(destination) != _sha256(source):
                shutil.copyfile(source, destination)
                shutil.copystat(source, destination)
        else:
            shutil.copy2(source, destination)


def _rewrite_paths(value: Any, pairs: tuple[tuple[str, str], ...]) -> Any:
    if isinstance(value, dict):
        return {key: _rewrite_paths(item, pairs) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite_paths(item, pairs) for item in value]
    if not isinstance(value, str):
        return value
    for old, new in pairs:
        old_norm = os.path.normcase(os.path.normpath(old))
        value_norm = os.path.normcase(os.path.normpath(value))
        if value_norm == old_norm:
            return new
        prefix = old_norm.rstrip("\\/") + os.sep
        if value_norm.startswith(prefix):
            suffix = value[len(old.rstrip("\\/")):]
            return new.rstrip("\\/") + suffix
    return value


def _rewrite_candidate_metadata(candidate_workspace: Path, candidate_profile: Path,
                                workspace: Path, profile: Path) -> None:
    pairs = ((str(candidate_workspace), str(workspace)), (str(candidate_profile), str(profile)))
    paths = [candidate_workspace / name for name in _WORKSPACE_FILES]
    paths += [candidate_workspace / "state" / "data" / "catalog" / ".MODULES" / "modules.catalog.json"]
    paths += [candidate_profile / name for name in _PROFILE_FILES if name.endswith(".json")]
    for path in paths:
        if not path.is_file():
            if path.name in {"ocean.gui-bridge.json", "ocean-dev.activation-log.json"}:
                continue
            raise DesktopUpdateError(f"Kandidat-Metadaten fehlen: {path.name}")
        value, _raw = _read_json_snapshot(path)
        rewritten = _rewrite_paths(value, pairs)
        if path.name == "ocean.install.json":
            rewritten["workspace"] = str(workspace.resolve(strict=True))
        _write_json_atomic(path, rewritten)


def _same_volume(left: Path, right: Path) -> bool:
    return os.stat(left).st_dev == os.stat(right).st_dev


def _candidate_identity(path: Path) -> dict[str, int]:
    stat = path.lstat()
    return {"device": int(stat.st_dev), "inode": int(stat.st_ino), "mode": int(stat.st_mode)}


def _matches_identity(path: Path, identity: dict[str, int]) -> bool:
    try:
        return _candidate_identity(path) == identity
    except OSError:
        return False


def _promotion_items(workspace: Path, candidate_workspace: Path,
                     profile: Path, candidate_profile: Path, backup: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    pairs: list[tuple[Path, Path, str]] = [
        (workspace / "modules", candidate_workspace / "modules", "directory"),
        (workspace / "skills", candidate_workspace / "skills", "directory"),
        (workspace / _CATALOG_REL, candidate_workspace / _CATALOG_REL, "file"),
    ]
    for name in _WORKSPACE_FILES:
        pairs.append((workspace / name, candidate_workspace / name, "file"))
    for name in _PROFILE_FILES:
        pairs.append((profile / name, candidate_profile / name, "file"))
    for name in _RUNTIME_FILES:
        pairs.append((workspace / name, candidate_workspace / ".candidate-does-not-exist" / name, "backup-only"))

    for index, (active, staged, kind) in enumerate(pairs):
        if kind != "backup-only" and (not staged.exists() or staged.is_symlink()):
            if active.name in {"ocean.gui-bridge.json", "ocean-dev.activation-log.json", "skills"} and not staged.exists():
                kind = "remove"
            else:
                raise DesktopUpdateError(f"Update-Kandidat fehlt oder ist umgeleitet: {staged}")
        if active.is_symlink():
            raise DesktopUpdateError(f"Aktiver Update-Pfad ist umgeleitet: {active}")
        if kind == "directory" and active.exists() and not active.is_dir():
            raise DesktopUpdateError(f"Aktiver Modulpfad ist kein Verzeichnis: {active}")
        if kind != "directory" and active.exists() and not active.is_file():
            raise DesktopUpdateError(f"Aktive Metadaten sind keine Datei: {active}")
        items.append({
            "active": str(active),
            "candidate": str(staged) if kind not in {"backup-only", "remove"} else None,
            "backup": str(backup / f"item-{index}"),
            "kind": kind,
            "old_exists": active.exists(),
            "candidate_identity": _candidate_identity(staged) if kind not in {"backup-only", "remove"} else None,
        })
    return items


def _save_journal(path: Path, journal: dict[str, Any]) -> None:
    _write_json_atomic(path, journal)


def _move_forward(items: list[dict[str, Any]], journal: dict[str, Any], journal_path: Path) -> None:
    for index, item in enumerate(items):
        active = Path(item["active"])
        backup = Path(item["backup"])
        candidate = Path(item["candidate"]) if item.get("candidate") else None
        backup.parent.mkdir(parents=True, exist_ok=True)
        journal["current_item"] = index
        journal["phase"] = "moving"
        _save_journal(journal_path, journal)
        if item["old_exists"]:
            os.replace(active, backup)
        journal["items"][index]["old_moved"] = bool(item["old_exists"])
        _save_journal(journal_path, journal)
        if candidate is not None:
            active.parent.mkdir(parents=True, exist_ok=True)
            os.replace(candidate, active)
        journal["items"][index]["candidate_moved"] = candidate is not None
        _save_journal(journal_path, journal)
    journal["phase"] = "promoted"
    _save_journal(journal_path, journal)


def _rollback_items(items: list[dict[str, Any]]) -> None:
    errors = []
    for item in reversed(items):
        active = Path(item["active"])
        backup = Path(item["backup"])
        candidate = Path(item["candidate"]) if item.get("candidate") else None
        try:
            if backup.exists():
                if active.exists():
                    if candidate is not None and not _matches_identity(active, item["candidate_identity"]):
                        raise DesktopUpdateError(f"Rollback-Ziel änderte sich unerwartet: {active}")
                    if active.is_dir():
                        shutil.rmtree(active)
                    else:
                        active.unlink()
                active.parent.mkdir(parents=True, exist_ok=True)
                os.replace(backup, active)
            elif not item["old_exists"] and active.exists():
                if candidate is not None and not _matches_identity(active, item["candidate_identity"]):
                    raise DesktopUpdateError(f"Rollback-Ziel änderte sich unerwartet: {active}")
                if active.is_dir():
                    shutil.rmtree(active)
                else:
                    active.unlink()
        except (OSError, DesktopUpdateError) as exc:
            errors.append(str(exc))
    if errors:
        raise DesktopUpdateError("Rollback unvollständig; Backup und Journal bleiben erhalten: " + "; ".join(errors))


def _cleanup_owned(path: Path, owner_root: Path) -> None:
    if not path.exists():
        return
    if path.is_symlink() or path.parent.resolve(strict=True) != owner_root.resolve(strict=True):
        raise DesktopUpdateError(f"Update-Aufräumpfad liegt außerhalb seines Eigentümers: {path}")
    if path.is_dir():
        _safe_tree(path)
        shutil.rmtree(path)
    else:
        path.unlink()


def promote_staged_generation(
    *,
    workspace: Path,
    candidate_workspace: Path,
    profile: Path,
    candidate_profile: Path,
    expected_previous_receipt_sha256: str,
    start_previous_after_rollback: Callable[[], dict[str, Any]],
    health_timeout: float,
    parent_closed: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    """Promote a composed candidate and restore the old exact generation on failure.

    The candidate must already have passed resolve/fetch/place, pinned-GUI
    validation, and composition completeness checks. No runtime is started in
    the staging workspace. A live candidate is started only after the active
    generation switch, while the lifecycle start lock remains held.
    """
    from tools import ocean_lifecycle as lifecycle
    from tools.install_binding import binding_for_runtime

    workspace = workspace.resolve(strict=True)
    candidate_workspace = candidate_workspace.resolve(strict=True)
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile = profile.resolve(strict=False)
    candidate_profile = candidate_profile.resolve(strict=True)
    if not _same_volume(workspace.parent, candidate_workspace.parent):
        raise DesktopUpdateError("Kandidat und Workspace liegen nicht auf demselben Volume.")
    if candidate_workspace.parent == workspace.parent and not candidate_workspace.name.startswith(".ocean-update-"):
        raise DesktopUpdateError("Kandidat liegt nicht in einem eigenen Ocean-Update-Stagingordner.")
    if candidate_workspace.is_relative_to(workspace) or workspace.is_relative_to(candidate_workspace):
        raise DesktopUpdateError("Kandidat und aktiver Workspace dürfen einander nicht enthalten.")
    stage_root = candidate_workspace.parent
    expected_profile = workspace.with_name(workspace.name + "-desktop")
    if (
        stage_root.parent != workspace.parent
        or not stage_root.name.startswith(".ocean-update-")
        or candidate_profile.parent != stage_root
        or profile != expected_profile
        or profile.is_symlink()
    ):
        raise DesktopUpdateError("Update-Staging- oder Profilpfad stimmt nicht mit dem Desktop-Vertrag überein.")
    if _sha256(workspace / lifecycle.INSTALL_STATE) != expected_previous_receipt_sha256:
        raise DesktopUpdateError("Der aktive Installationsstand änderte sich während der Paketprüfung.")

    old_install, old_receipt_bytes = _read_json_snapshot(workspace / lifecycle.INSTALL_STATE)
    if binding_for_runtime(old_install, old_receipt_bytes, workspace) is None:
        raise DesktopUpdateError("Die vorhandene Installation ist nicht an diesen Host und Workspace gebunden.")
    old_runtime = lifecycle._read_json(workspace / lifecycle.RUNTIME_STATE, missing={})
    if old_runtime and old_runtime.get("status") != "stopped":
        raise DesktopUpdateError("Ein vorhandener Runtime-Owner ist aktiv oder nicht nachweislich gestoppt.")
    if old_runtime and lifecycle._runtime_endpoint_open(old_runtime):
        raise DesktopUpdateError("Der gespeicherte Runtime-Endpunkt ist noch aktiv; Update abgebrochen.")

    candidate_install_path = candidate_workspace / lifecycle.INSTALL_STATE
    candidate_install, _candidate_bytes = _read_json_snapshot(candidate_install_path)
    readiness = (candidate_install.get("plan") or {}).get("readiness") or {}
    if readiness.get("full_composition") is not True or readiness.get("required_components_missing"):
        raise DesktopUpdateError("Die neue Paketkomposition ist nicht vollständig.")
    if candidate_install.get("desktop_package", {}).get("schema") != "ellmos.ocean-desktop-package.v1":
        raise DesktopUpdateError("Dem Paketkandidaten fehlt die geprüfte Ressourcenidentität.")

    _rewrite_candidate_metadata(candidate_workspace, candidate_profile, workspace, profile)
    candidate_install, candidate_bytes = _read_json_snapshot(candidate_install_path)
    if binding_for_runtime(candidate_install, candidate_bytes, workspace) is None:
        raise DesktopUpdateError("Die neue Installationsquittung lässt sich nicht an den Zielworkspace binden.")

    backup = profile / f".update-backup-{uuid.uuid4().hex}"
    journal_path = profile / JOURNAL_NAME
    if journal_path.exists():
        raise DesktopUpdateError("Eine frühere Desktop-Update-Transaktion muss zuerst wiederhergestellt werden.")
    _safe_tree(candidate_workspace / "modules")
    _safe_tree(candidate_workspace / "skills") if (candidate_workspace / "skills").exists() else None
    journal: dict[str, Any] | None = None
    try:
        with lifecycle._start_lock(workspace):
            if parent_closed():
                raise DesktopUpdateError("Die Desktop-App wurde vor der Generationserneuerung geschlossen.")
            if _sha256(workspace / lifecycle.INSTALL_STATE) != expected_previous_receipt_sha256:
                raise DesktopUpdateError("Die vorhandene Installation änderte sich vor der Aktivierung.")
            _assert_runtime_stopped(workspace, expected_previous_receipt_sha256)
            live = lifecycle._read_json(workspace / lifecycle.RUNTIME_STATE, missing={})
            if live and live.get("status") != "stopped":
                raise DesktopUpdateError("Eine fremde Runtime wurde vor der Aktivierung gestartet.")
            if live and lifecycle._runtime_endpoint_open(live):
                raise DesktopUpdateError("Der gespeicherte Runtime-Endpunkt wurde vor der Aktivierung aktiv.")
            old_launch = old_install.get("runtime_launch")
            if isinstance(old_launch, dict):
                old_host, old_port = old_launch.get("host"), old_launch.get("port")
                if (
                    old_host in {"127.0.0.1", "localhost"}
                    and isinstance(old_port, int)
                    and lifecycle._tcp_endpoint_open(old_host, old_port)
                ):
                    raise DesktopUpdateError("Ein Runtime-Endpunkt wurde vor der Aktivierung belegt.")
            _safe_tree(workspace / "modules")
            if (workspace / "skills").exists():
                _safe_tree(workspace / "skills")
            state_was_present = (workspace / "state").exists()
            state_before = _tree_sha256(workspace / "state")
            backup.mkdir(parents=True)
            try:
                _copy_state_snapshot(workspace / "state", backup / "state-snapshot")
                items = _promotion_items(workspace, candidate_workspace, profile, candidate_profile, backup)
            except BaseException:
                _cleanup_owned(backup, profile)
                raise
            journal = {
                "schema": JOURNAL_SCHEMA,
                "phase": "prepared",
                "workspace": str(workspace),
                "candidate_root": str(stage_root),
                "backup_root": str(backup),
                "old_receipt_sha256": expected_previous_receipt_sha256,
                "candidate_receipt_sha256": _sha256(candidate_install_path),
                "old_runtime_launch": old_install.get("runtime_launch") or {},
                "candidate_runtime_launch": candidate_install.get("runtime_launch") or {},
                "state_snapshot": str(backup / "state-snapshot"),
                "state_was_present": state_was_present,
                "state_before_sha256": state_before,
                "items": items,
            }
            _save_journal(journal_path, journal)
            try:
                _move_forward(items, journal, journal_path)
                if parent_closed():
                    raise DesktopUpdateError("Die Desktop-App wurde während der Generationserneuerung geschlossen.")
            except BaseException as promote_error:
                _assert_runtime_stopped(
                    workspace, {journal["old_receipt_sha256"], journal["candidate_receipt_sha256"]},
                    known_launches=(journal["old_runtime_launch"], journal["candidate_runtime_launch"]),
                )
                _rollback_items(items)
                if _tree_sha256(workspace / "state") != state_before:
                    _restore_state_snapshot(workspace / "state", backup / "state-snapshot",
                                            was_present=state_was_present)
                journal["phase"] = "rolled-back"
                _save_journal(journal_path, journal)
                if parent_closed():
                    _cleanup_owned(backup, profile)
                    _cleanup_owned(stage_root, stage_root.parent)
                    journal_path.unlink(missing_ok=True)
                    return {"closed": True, "reused": False}
                previous = start_previous_after_rollback()
                journal["restored_runtime_instance_id"] = previous.get("runtime", {}).get("instance_id")
                _save_journal(journal_path, journal)
                previous["update_rolled_back"] = True
                previous["update_error"] = str(promote_error)
                _cleanup_owned(backup, profile)
                _cleanup_owned(stage_root, stage_root.parent)
                journal_path.unlink(missing_ok=True)
                return previous
            journal["phase"] = "starting"
            _save_journal(journal_path, journal)
            try:
                started = lifecycle._start_installed_runtime_locked(workspace, health_timeout=health_timeout)
                if started.get("reused") is not False:
                    raise DesktopUpdateError("Die Desktop-App hat keine eigene neue Runtime-Instanz erhalten.")
            except BaseException as start_error:
                _assert_runtime_stopped(workspace, journal["candidate_receipt_sha256"])
                _rollback_items(items)
                if _tree_sha256(workspace / "state") != state_before:
                    _restore_state_snapshot(workspace / "state", backup / "state-snapshot",
                                            was_present=state_was_present)
                journal["phase"] = "rolled-back"
                _save_journal(journal_path, journal)
                if parent_closed():
                    _cleanup_owned(backup, profile)
                    _cleanup_owned(stage_root, stage_root.parent)
                    journal_path.unlink(missing_ok=True)
                    return {"closed": True, "reused": False}
                try:
                    previous = start_previous_after_rollback()
                except BaseException as old_error:
                    raise DesktopUpdateError(
                        f"Neuer Start fehlgeschlagen ({start_error}); alter Stand wurde restauriert, "
                        f"aber seine Startprüfung schlug fehl ({old_error})."
                    ) from old_error
                journal["phase"] = "rolled-back"
                journal["restored_runtime_instance_id"] = previous.get("runtime", {}).get("instance_id")
                _save_journal(journal_path, journal)
                previous["update_rolled_back"] = True
                previous["update_error"] = str(start_error)
                _cleanup_owned(backup, profile)
                _cleanup_owned(stage_root, stage_root.parent)
                journal_path.unlink(missing_ok=True)
                return previous
            journal["phase"] = "committed"
            journal["runtime_instance_id"] = started["runtime"].get("instance_id")
            _save_journal(journal_path, journal)
            try:
                _retain_previous_generation(
                    backup=backup, profile=profile, stage_root=stage_root,
                    journal=journal, journal_path=journal_path,
                )
            except OSError:
                # Committed state is authoritative; next boot can finish cleanup.
                pass
            return started
    except BaseException:
        if journal is not None and journal.get("phase") not in {"committed", "rolled-back", "archived"}:
            # Preserve the journal and backups for the next guardian's recovery.
            raise
        raise


def recover_interrupted_update(workspace: Path) -> bool:
    """Roll back an uncommitted interrupted generation before normal startup."""
    from tools import ocean_lifecycle as lifecycle
    from tools.install_binding import runtime_binding_matches

    workspace = workspace.resolve(strict=True)
    profile = workspace.with_name(workspace.name + "-desktop")
    journal_path = profile / JOURNAL_NAME
    if not journal_path.exists():
        return False
    if journal_path.is_symlink():
        raise DesktopUpdateError("Update-Journal ist umgeleitet.")
    journal, _raw = _read_json_snapshot(journal_path)
    if journal.get("schema") != JOURNAL_SCHEMA or journal.get("workspace") != str(workspace):
        raise DesktopUpdateError("Vorhandenes Update-Journal ist nicht diesem Workspace zugeordnet.")
    backup = Path(str(journal.get("backup_root", "")))
    phase = journal.get("phase")
    if phase in {"committed-retaining", "archived"}:
        retained = Path(str(journal.get("retained_generation_path", "")))
        original_backup = profile / str(journal.get("original_backup_name", ""))
        if retained.parent != profile / _GENERATION_HISTORY or backup not in {original_backup, retained}:
            raise DesktopUpdateError("Update-Journal verweist auf ein ungültiges Vorversionsarchiv.")
        if backup.is_symlink() or retained.is_symlink():
            raise DesktopUpdateError("Update-Backup ist umgeleitet.")
    elif backup.parent != profile or not backup.name.startswith(".update-backup-") or backup.is_symlink():
        raise DesktopUpdateError("Update-Journal verweist auf ein ungültiges Backupziel.")
    items = journal.get("items")
    if not isinstance(items, list):
        raise DesktopUpdateError("Update-Journal enthält keine gültige Dateiliste.")
    with lifecycle._start_lock(workspace):
        if phase in {"committed", "rolled-back", "committed-retaining", "archived"}:
            expected_receipt = (
                journal.get("candidate_receipt_sha256")
                if phase in {"committed", "committed-retaining", "archived"}
                else journal.get("old_receipt_sha256")
            )
            if _sha256(workspace / lifecycle.INSTALL_STATE) != expected_receipt:
                raise DesktopUpdateError("Der abgeschlossene Update-Stand stimmt nicht mit seinem Journal überein.")
            runtime = lifecycle._read_json(workspace / lifecycle.RUNTIME_STATE, missing={})
            if runtime.get("status") == "running":
                expected_instance = (
                    journal.get("runtime_instance_id")
                    if phase in {"committed", "committed-retaining", "archived"}
                    else journal.get("restored_runtime_instance_id")
                )
                install, raw = _read_json_snapshot(workspace / lifecycle.INSTALL_STATE)
                if (
                    not expected_instance
                    or runtime.get("instance_id") != expected_instance
                    or not runtime_binding_matches(install, raw, runtime, workspace)
                ):
                    raise DesktopUpdateError("Unbekannte Runtime aktiv; Update-Cleanup stoppt fail-closed.")
                stopped = lifecycle.down_for_workspace(workspace)
                if not isinstance(stopped, dict) or stopped.get("stopped") is not True:
                    raise DesktopUpdateError("Recovery erhielt keine Stop-Bestätigung; Backup bleibt erhalten.")
            _assert_runtime_stopped(workspace, expected_receipt)
            if journal.get("phase") in {"committed-retaining", "archived"}:
                retained = Path(str(journal.get("retained_generation_path", "")))
                if retained.parent != profile / _GENERATION_HISTORY:
                    raise DesktopUpdateError("Journal verweist auf ein ungültiges Vorversionsarchiv.")
                if retained.exists():
                    _verify_retained_generation(retained, journal)
                elif journal.get("phase") == "committed-retaining":
                    backup_pending = profile / str(journal.get("original_backup_name", ""))
                    if backup_pending.parent != profile or not backup_pending.name.startswith(".update-backup-"):
                        raise DesktopUpdateError("Unvollständige Archivierung hat kein gültiges Backup.")
                    os.replace(backup_pending, retained)
                    _verify_retained_generation(retained, journal)
                else:
                    raise DesktopUpdateError("Abgeschlossenes Vorversionsarchiv fehlt.")
                candidate_root = Path(str(journal.get("candidate_root", "")))
                if candidate_root.parent != workspace.parent or not candidate_root.name.startswith(".ocean-update-"):
                    raise DesktopUpdateError("Update-Journal verweist auf ein ungültiges Stagingziel.")
                if candidate_root.exists():
                    _cleanup_owned(candidate_root, workspace.parent)
                journal_path.unlink(missing_ok=True)
                return True
            if phase == "committed":
                candidate_root = Path(str(journal.get("candidate_root", "")))
                if candidate_root.parent != workspace.parent or not candidate_root.name.startswith(".ocean-update-"):
                    raise DesktopUpdateError("Update-Journal verweist auf ein ungültiges Stagingziel.")
                _retain_previous_generation(
                    backup=backup, profile=profile, stage_root=candidate_root,
                    journal=journal, journal_path=journal_path,
                )
                return True
            if backup.exists():
                _cleanup_owned(backup, profile)
            candidate_root = Path(str(journal.get("candidate_root", "")))
            if candidate_root.parent != workspace.parent or not candidate_root.name.startswith(".ocean-update-"):
                raise DesktopUpdateError("Update-Journal verweist auf ein ungültiges Stagingziel.")
            _cleanup_owned(candidate_root, workspace.parent)
            journal_path.unlink(missing_ok=True)
            return True
        candidate_root = Path(str(journal.get("candidate_root", "")))
        if candidate_root.parent != workspace.parent or not candidate_root.name.startswith(".ocean-update-"):
            raise DesktopUpdateError("Update-Journal verweist auf ein ungültiges Stagingziel.")
        candidate_workspace = candidate_root / "workspace"
        candidate_profile = candidate_root / "profile"
        expected_active = [workspace / "modules", workspace / "skills", workspace / _CATALOG_REL]
        expected_active.extend(workspace / name for name in _WORKSPACE_FILES)
        expected_active.extend(profile / name for name in _PROFILE_FILES)
        expected_active.extend(workspace / name for name in _RUNTIME_FILES)
        expected_candidates = [candidate_workspace / "modules", candidate_workspace / "skills", candidate_workspace / _CATALOG_REL]
        expected_candidates.extend(candidate_workspace / name for name in _WORKSPACE_FILES)
        expected_candidates.extend(candidate_profile / name for name in _PROFILE_FILES)
        expected_candidates.extend([None, None])
        if len(items) != len(expected_active):
            raise DesktopUpdateError("Update-Journal hat eine unerwartete Anzahl an Zielen.")
        for item, active_expected, candidate_expected, index in zip(items, expected_active, expected_candidates,
                                                                  range(len(items)), strict=True):
            if item.get("active") != str(active_expected) or item.get("backup") != str(backup / f"item-{index}"):
                raise DesktopUpdateError("Update-Journal enthält einen fremden aktiven oder Backup-Pfad.")
            candidate_value = item.get("candidate")
            allowed_candidates = {None, str(candidate_expected)} if candidate_expected is not None else {None}
            if candidate_value not in allowed_candidates:
                raise DesktopUpdateError("Update-Journal enthält einen fremden Kandidatenpfad.")
        if journal.get("state_snapshot") != str(backup / "state-snapshot"):
            raise DesktopUpdateError("Update-Journal enthält einen fremden state-Snapshotpfad.")
        runtime = lifecycle._read_json(workspace / lifecycle.RUNTIME_STATE, missing={})
        if runtime.get("status") == "running":
            install, raw = _read_json_snapshot(workspace / lifecycle.INSTALL_STATE)
            if not runtime_binding_matches(install, raw, runtime, workspace):
                raise DesktopUpdateError("Ungebundene Runtime aktiv; Update-Recovery stoppt fail-closed.")
            if _sha256(workspace / lifecycle.INSTALL_STATE) != journal.get("candidate_receipt_sha256"):
                raise DesktopUpdateError("Aktive Runtime stimmt nicht mit der Kandidatenquittung überein.")
            stopped = lifecycle.down_for_workspace(workspace)
            if not isinstance(stopped, dict) or stopped.get("stopped") is not True:
                raise DesktopUpdateError("Recovery erhielt keine Stop-Bestätigung; Backup bleibt erhalten.")
        accepted_receipts = {journal["candidate_receipt_sha256"]}
        if journal.get("phase") in {"prepared", "moving"}:
            accepted_receipts.add(journal["old_receipt_sha256"])
        _assert_runtime_stopped(
            workspace, accepted_receipts,
            known_launches=(journal.get("old_runtime_launch") or {}, journal.get("candidate_runtime_launch") or {}),
        )
        _rollback_items(items)
        if _tree_sha256(workspace / "state") != journal.get("state_before_sha256"):
            _restore_state_snapshot(
                workspace / "state", Path(str(journal["state_snapshot"])),
                was_present=bool(journal.get("state_was_present")),
            )
        if _sha256(workspace / lifecycle.INSTALL_STATE) != journal.get("old_receipt_sha256"):
            raise DesktopUpdateError("Recovery konnte die frühere Installationsquittung nicht bestätigen.")
        _cleanup_owned(backup, profile)
        _cleanup_owned(candidate_root, workspace.parent)
        journal_path.unlink(missing_ok=True)
    return True
