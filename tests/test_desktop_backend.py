"""Ownership checks for the packaged desktop backend bridge."""
import contextlib
import ctypes
import json
import hashlib
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from tools import desktop_backend, desktop_update, ocean_lifecycle
from tools.package_desktop_runtime import _keep_git_repository_after_packaging
from tools.install_binding import RUNTIME_SCHEMA, new_install_binding


@pytest.mark.parametrize("recorded_instance,stops", [("owned-instance", True), ("foreign-instance", False)])
def test_stop_requires_the_original_instance(tmp_path, monkeypatch, recorded_instance, stops):
    state = {"instance_id": recorded_instance, "status": "running"}
    (tmp_path / ocean_lifecycle.RUNTIME_STATE).write_text(json.dumps(state), encoding="utf-8")
    calls = []

    def stop(workspace):
        calls.append(workspace)
        return {"stopped": True}

    monkeypatch.setattr(ocean_lifecycle, "down_for_workspace", stop)
    if stops:
        desktop_backend._stop_owned_runtime(tmp_path, "owned-instance")
        assert calls == [tmp_path]
    else:
        with pytest.raises(desktop_backend.DesktopRuntimeError, match="fremde Ocean-Instanz"):
            desktop_backend._stop_owned_runtime(tmp_path, "owned-instance")
        assert not calls

def test_closed_desktop_pipe_skips_workspace_creation(tmp_path):
    workspace = tmp_path / "workspace"
    desktop_backend._serve(workspace, tmp_path, lambda: True)
    assert not list(tmp_path.iterdir())


def test_desktop_update_passes_package_identity_to_composition(tmp_path, monkeypatch):
    resources = tmp_path / "resources"
    executable = resources / "python" / "python.exe"
    executable.parent.mkdir(parents=True)
    executable.touch()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ocean_lifecycle.INSTALL_STATE).write_text("{}", encoding="utf-8")
    identity = {"fingerprint": "a" * 64}
    events = []

    def compose(*, candidate_workspace, options, **_):
        assert candidate_workspace != workspace
        assert options["desktop_package_identity"] == identity
        events.append("composed")

    def promote(**_):
        events.append("promoted")
        return {"reused": False, "runtime": {
            "instance_id": "updated", "url": "http://127.0.0.1:8123", "status": "running", "health": "ok",
        }}

    monkeypatch.setattr(desktop_backend, "__file__", str(resources / "desktop_backend.py"))
    monkeypatch.setattr(desktop_backend.sys, "executable", str(executable))
    monkeypatch.setattr(desktop_backend, "_configure_environment", lambda *_: None)
    monkeypatch.setattr(desktop_backend, "_prepare_package", lambda *_: {"desktop_package_identity": identity})
    monkeypatch.setattr(desktop_backend, "_compose_update_candidate", compose)
    monkeypatch.setattr(desktop_backend, "_stop_owned_runtime", lambda *_: events.append("stopped"))
    monkeypatch.setattr(ocean_lifecycle, "_start_lock", lambda *_: contextlib.nullcontext())
    monkeypatch.setattr(desktop_update, "validate_existing_owner", lambda *_: None)
    monkeypatch.setattr(desktop_update, "promote_staged_generation", promote)

    desktop_backend._serve(workspace, resources, lambda: "promoted" in events)

    assert events == ["composed", "promoted", "stopped"]


def test_packaged_detached_git_sources_survive_file_only_copy(tmp_path):
    git_path = shutil.which("git")
    if git_path is None:
        pytest.skip("Git is required for the packaged-source test")
    git = Path(git_path)
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run([git, "-C", source, "init", "--quiet", "-b", "seed"], check=True)
    subprocess.run(
        [git, "-C", source, "-c", "user.name=Ocean Test", "-c", "user.email=test@example.com",
         "-c", "commit.gpgSign=false", "commit", "--allow-empty", "--quiet", "-m", "seed"],
        check=True,
    )
    commit = desktop_backend._git(git, source, "rev-parse", "HEAD")
    desktop_backend._git(git, source, "checkout", "--detach", commit)
    desktop_backend._git(git, source, "update-ref", "-d", "refs/heads/seed")
    _keep_git_repository_after_packaging(git, source, commit)

    installed = tmp_path / "installed"
    for path in source.rglob("*"):
        if path.is_file():
            target = installed / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
    assert desktop_backend._git(git, installed, "rev-parse", "HEAD") == commit

    alternates = installed / ".git" / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text((source / ".git" / "objects").as_posix() + "\n", encoding="utf-8")
    with pytest.raises(desktop_backend.DesktopRuntimeError, match="unabhängigen Git-Objektspeicher"):
        _keep_git_repository_after_packaging(git, installed, commit)


def test_current_package_path_handles_no_package_and_buffer_query():
    calls = []

    def no_package(length, buffer):
        calls.append(buffer)
        return desktop_backend.APPMODEL_ERROR_NO_PACKAGE

    assert desktop_backend._read_current_package_path(no_package) is None
    assert calls == [None]

    package_root = r"C:\Program Files\WindowsApps\Ocean_0.2.42_x64__example"

    def packaged(length, buffer):
        length_value = ctypes.cast(length, ctypes.POINTER(ctypes.c_uint32)).contents
        if buffer is None:
            length_value.value = len(package_root) + 1
            return desktop_backend.ERROR_INSUFFICIENT_BUFFER
        for index, character in enumerate(package_root + "\0"):
            buffer[index] = character
        return 0

    assert desktop_backend._read_current_package_path(packaged) == Path(package_root)


def test_msix_repository_allowlist_is_package_bound_and_path_exact(tmp_path):
    package_root = tmp_path / "msix"
    resources = package_root / "ocean-runtime"
    repository = resources / "composition" / "bach"
    (repository / ".git").mkdir(parents=True)
    actual = desktop_backend._msix_git_repositories(
        resources, package_root, ["composition/bach"],
    )
    assert actual == [repository.resolve()]

    other_resources = package_root / "other-resources"
    other_resources.mkdir(parents=True)
    with pytest.raises(desktop_backend.DesktopRuntimeError, match="stimmt nicht"):
        desktop_backend._msix_git_repositories(
            other_resources, package_root, ["composition/bach"],
        )

    with pytest.raises(desktop_backend.DesktopRuntimeError, match="ungültige relative Ressource"):
        desktop_backend._package_child(package_root, "../outside")


def test_msix_repository_allowlist_rejects_reparse_points(tmp_path, monkeypatch):
    package_root = tmp_path / "msix"
    resources = package_root / "ocean-runtime"
    repository = resources / "ocean"
    (repository / ".git" / "objects" / "info").mkdir(parents=True)
    original = desktop_backend._is_reparse_point
    monkeypatch.setattr(
        desktop_backend, "_is_reparse_point",
        lambda path: Path(path) == repository or original(path),
    )

    with pytest.raises(desktop_backend.DesktopRuntimeError, match="umgeleitet|Umleitung"):
        desktop_backend._msix_git_repositories(resources, package_root, ["ocean"])


def test_msix_repository_allowlist_rejects_external_objects(tmp_path):
    package_root = tmp_path / "msix"
    resources = package_root / "ocean-runtime"
    repository = resources / "ocean"
    (repository / ".git" / "objects" / "info").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    alternates = repository / ".git" / "objects" / "info" / "alternates"
    alternates.write_text(str(outside) + "\n", encoding="utf-8")
    with pytest.raises(desktop_backend.DesktopRuntimeError, match="externen Objektspeicher"):
        desktop_backend._msix_git_repositories(resources, package_root, ["ocean"])


def test_unpacked_process_clears_safe_directories(tmp_path):
    git = Path(shutil.which("git") or "git")
    state = tmp_path / "profile"
    state.mkdir()
    config = state / "package.gitconfig"
    config.write_text('[safe]\n\tdirectory = "*"\n', encoding="utf-8")
    config, repositories = desktop_backend._reset_package_gitconfig(
        git=git, resources=tmp_path / "unused", state=state, package_root=None,
        relative_repositories=["ocean", "composition/recipe"],
    )
    assert repositories == []
    assert config.read_text(encoding="utf-8") == ""


def _init_test_git_repo(git: Path, repository: Path) -> str:
    repository.mkdir(parents=True)
    subprocess.run([str(git), "-C", str(repository), "init", "--quiet", "-b", "main"], check=True)
    subprocess.run(
        [str(git), "-C", str(repository), "-c", "user.name=Ocean Test",
         "-c", "user.email=test@example.invalid", "-c", "commit.gpgSign=false",
         "commit", "--allow-empty", "--quiet", "-m", "seed"],
        check=True,
    )
    return subprocess.run(
        [str(git), "-C", str(repository), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_msix_safe_directory_allows_only_verified_package_git_and_keeps_file_mirrors(tmp_path, monkeypatch):
    git_path = shutil.which("git")
    if git_path is None:
        pytest.skip("Git is required for the packaged ownership regression")
    git = Path(git_path)
    package_root = tmp_path / "package"
    resources = package_root / "ocean-runtime"
    repository = resources / "composition" / "module-mirrors" / "bach"
    commit = _init_test_git_repo(git, repository)
    unlisted = tmp_path / "unlisted"
    _init_test_git_repo(git, unlisted)
    state = tmp_path / "profile"
    state.mkdir()

    for name in ("GIT_CONFIG_SYSTEM", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(state / "package.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("HOME", str(state / "home"))

    before = subprocess.run(
        [str(git), "-C", str(repository), "rev-parse", "HEAD"],
        check=False, capture_output=True, text=True,
    )
    if before.returncode == 0:
        pytest.skip("Dieses Git-Build unterstützt GIT_TEST_ASSUME_DIFFERENT_OWNER nicht")
    assert before.returncode == 128
    assert "dubious ownership" in before.stderr.lower()

    monkeypatch.setattr(desktop_backend, "_current_package_root", lambda: package_root)
    config, repositories = desktop_backend._reset_package_gitconfig(
        git=git, resources=resources, state=state, package_root=package_root,
        relative_repositories=["composition/module-mirrors/bach"],
    )
    assert repositories == [repository.resolve()]
    assert desktop_backend._git(git, repository, "rev-parse", "HEAD") == commit
    with pytest.raises(desktop_backend.DesktopRuntimeError, match="rev-parse"):
        desktop_backend._git(git, unlisted, "rev-parse", "HEAD")
    safe_directories = subprocess.run(
        [str(git), "config", "--file", str(config), "--get-all", "safe.directory"],
        check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    assert safe_directories == [str(repository.resolve())]

    remote_url = "https://github.com/ellmos-ai/ocean-a15-fixture"
    subprocess.run(
        [str(git), "config", "--file", str(config), "--add",
         f"url.{repository.as_uri()}.insteadOf", remote_url],
        check=True,
    )
    mirror_read = subprocess.run(
        [str(git), "ls-remote", remote_url, "HEAD"],
        check=False, capture_output=True, text=True,
    )
    assert mirror_read.returncode == 0, mirror_read.stderr
    assert commit in mirror_read.stdout


def test_package_identity_binds_msix_root_without_changing_unpacked_identity(tmp_path):
    index = {"schema": "ellmos.ocean-desktop-resources.v1", "ocean_commit": "a" * 40}
    expected_unpacked = hashlib.sha256(
        json.dumps(index, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert desktop_backend._desktop_package_identity(index, None)["fingerprint"] == expected_unpacked
    first_root = tmp_path / "msix-v1"
    second_root = tmp_path / "msix-v2"
    first_root.mkdir()
    second_root.mkdir()
    first = desktop_backend._desktop_package_identity(index, first_root)
    second = desktop_backend._desktop_package_identity(index, second_root)
    assert first["fingerprint"] != second["fingerprint"]


def _write_update_fixture(workspace: Path, candidate_workspace: Path, profile: Path,
                          candidate_profile: Path) -> tuple[bytes, str]:
    workspace.mkdir(parents=True)
    candidate_workspace.mkdir(parents=True)
    profile.mkdir(parents=True)
    candidate_profile.mkdir(parents=True)
    for root, name, content in (
        (workspace, "modules/wiki/module.txt", "old module"),
        (candidate_workspace, "modules/wiki/module.txt", "new module"),
        (workspace, "skills/local-extra/SKILL.md", "user-edited existing skill"),
        (candidate_workspace, "skills/packaged-new/SKILL.md", "new packaged skill"),
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    db = workspace / "state/data/bach.db"
    db.parent.mkdir(parents=True)
    db.write_bytes(b"synthetic user tasks: task-1\x00v1")
    old_module_catalog = workspace / "state/data/catalog/.MODULES/modules.catalog.json"
    old_module_catalog.parent.mkdir(parents=True)
    old_module_catalog.write_text('{"generation":"v1"}\n', encoding="utf-8")
    candidate_catalog = candidate_workspace / "state/data/catalog/.MODULES/modules.catalog.json"
    candidate_catalog.parent.mkdir(parents=True)
    candidate_catalog.write_text('{"generation":"v2"}\n', encoding="utf-8")

    old_install = {
        "schema": "ellmos.open-ocean-install-state.v1",
        "workspace": str(workspace.resolve()),
        "binding": new_install_binding(),
        "runtime_launch": {"host": "127.0.0.1", "port": 0},
        "plan": {"readiness": {"full_composition": True, "required_components_missing": []},
                 "transaction": {"components": []}},
        "projection": {"manifest": str(workspace / "sovereign.manifest.json"),
                       "lock": str(workspace / "sovereign.lock.json")},
        "desktop_package": {"schema": "ellmos.ocean-desktop-package.v1", "fingerprint": "1" * 64},
    }
    old_bytes = (json.dumps(old_install) + "\n").encode("utf-8")
    (workspace / "ocean.install.json").write_bytes(old_bytes)
    (workspace / "sovereign.manifest.json").write_text(json.dumps({"path": str(workspace)}), encoding="utf-8")
    (workspace / "sovereign.lock.json").write_text('{"generation":"v1"}\n', encoding="utf-8")
    (workspace / "ocean.gui-bridge.json").write_text(json.dumps({"plan_paths": {"root": str(profile)}}), encoding="utf-8")
    (workspace / ocean_lifecycle.RUNTIME_STATE).write_text(json.dumps({
        "schema": RUNTIME_SCHEMA, "instance_id": str(uuid.uuid4()), "status": "stopped",
        "runtime_url": "http://127.0.0.1:0",
    }), encoding="utf-8")
    (workspace / ocean_lifecycle.RUNTIME_SPEC).write_text('{"bind":{"host":"127.0.0.1","port":0}}\n',
                                                         encoding="utf-8")
    (profile / "package.gitconfig").write_text("old profile\n", encoding="utf-8")
    (profile / "modules.catalog.json").write_text('{"generation":"v1"}\n', encoding="utf-8")
    (profile / "component-bindings.json").write_text('{"generation":"v1"}\n', encoding="utf-8")

    candidate_install = {
        "schema": "ellmos.open-ocean-install-state.v1",
        "workspace": str(candidate_workspace.resolve()),
        "binding": new_install_binding(),
        "runtime_launch": {"host": "127.0.0.1", "port": 0},
        "plan": {"readiness": {"full_composition": True, "required_components_missing": []},
                 "transaction": {"components": []}},
        "projection": {"manifest": str(candidate_workspace / "sovereign.manifest.json"),
                       "lock": str(candidate_workspace / "sovereign.lock.json")},
        "desktop_package": {"schema": "ellmos.ocean-desktop-package.v1", "fingerprint": "2" * 64},
    }
    (candidate_workspace / "ocean.install.json").write_text(json.dumps(candidate_install), encoding="utf-8")
    (candidate_workspace / "sovereign.manifest.json").write_text(
        json.dumps({"path": str(candidate_workspace)}), encoding="utf-8",
    )
    (candidate_workspace / "sovereign.lock.json").write_text('{"generation":"v2"}\n', encoding="utf-8")
    (candidate_workspace / "ocean.gui-bridge.json").write_text(
        json.dumps({"plan_paths": {"root": str(candidate_profile)}}), encoding="utf-8",
    )
    for filename in ("package.gitconfig", "modules.catalog.json", "component-bindings.json"):
        content = "new package profile\n" if filename == "package.gitconfig" else '{"generation":"v2"}\n'
        (candidate_profile / filename).write_text(content, encoding="utf-8")
    (workspace / "ocean-dev.activation-log.json").write_text(json.dumps({
        "schema": "ellmos.open-ocean-activation-log.v1",
        "entries": [{"type": "skill", "ref": "skill:local-extra", "id": "local-extra",
                     "dest": str(workspace / "skills/local-extra")}],
    }), encoding="utf-8")
    (candidate_workspace / "ocean-dev.activation-log.json").write_text(json.dumps({
        "schema": "ellmos.open-ocean-activation-log.v1",
        "entries": [{"type": "skill", "ref": "skill:packaged-new", "id": "packaged-new",
                     "dest": str(candidate_workspace / "skills/packaged-new")}],
    }), encoding="utf-8")
    return old_bytes, hashlib.sha256(old_bytes).hexdigest()


def test_staged_desktop_update_promotes_pins_and_preserves_user_database(tmp_path, monkeypatch):
    workspace = tmp_path / "app" / "ocean"
    stage_root = workspace.parent / ".ocean-update-success"
    candidate_workspace = stage_root / "workspace"
    profile = workspace.with_name(workspace.name + "-desktop")
    candidate_profile = stage_root / "profile"
    old_bytes, old_sha = _write_update_fixture(workspace, candidate_workspace, profile, candidate_profile)
    db = workspace / "state/data/bach.db"
    db_before = db.read_bytes()
    db_identity = db.stat().st_ino

    def fake_start(active_workspace, *, health_timeout):
        install, raw = ocean_lifecycle._read_json_snapshot(active_workspace / ocean_lifecycle.INSTALL_STATE)
        binding = ocean_lifecycle.binding_for_runtime(install, raw, active_workspace)
        runtime = {
            "schema": RUNTIME_SCHEMA, "instance_id": str(uuid.uuid4()),
            "status": "running", "runtime_url": "http://127.0.0.1:0", "install_binding": binding,
        }
        (active_workspace / ocean_lifecycle.RUNTIME_STATE).write_text(json.dumps(runtime), encoding="utf-8")
        return {"runtime": {"instance_id": runtime["instance_id"], "url": runtime["runtime_url"]},
                "reused": False}

    monkeypatch.setattr(ocean_lifecycle, "_start_installed_runtime_locked", fake_start)
    result = desktop_update.promote_staged_generation(
        workspace=workspace, candidate_workspace=candidate_workspace, profile=profile,
        candidate_profile=candidate_profile, expected_previous_receipt_sha256=old_sha,
        start_previous_after_rollback=lambda: pytest.fail("rollback callback should not run"),
        health_timeout=1,
    )
    assert result["reused"] is False
    assert (workspace / "modules/wiki/module.txt").read_text(encoding="utf-8") == "new module"
    assert json.loads((workspace / "ocean.install.json").read_text(encoding="utf-8"))["desktop_package"]["fingerprint"] == "2" * 64
    assert db.read_bytes() == db_before
    assert db.stat().st_ino == db_identity
    assert (workspace / "skills/packaged-new/SKILL.md").read_text(encoding="utf-8") == "new packaged skill"
    activation = json.loads((workspace / "ocean-dev.activation-log.json").read_text(encoding="utf-8"))
    assert activation["entries"][0]["dest"] == str(workspace / "skills/packaged-new")
    assert not (profile / desktop_update.JOURNAL_NAME).exists()
    assert not stage_root.exists()
    history = profile / desktop_update._GENERATION_HISTORY
    previous = list(history.glob("generation-*"))
    assert len(previous) == 1
    descriptor = json.loads((previous[0] / "previous-generation.json").read_text(encoding="utf-8"))
    assert descriptor["previous_receipt_sha256"] == old_sha
    assert (previous[0] / "item-0/wiki/module.txt").read_text(encoding="utf-8") == "old module"
    assert (previous[0] / "item-1/local-extra/SKILL.md").read_text(encoding="utf-8") == "user-edited existing skill"
    assert hashlib.sha256(old_bytes).hexdigest() == old_sha


def test_failed_desktop_update_restores_exact_generation_and_database(tmp_path, monkeypatch):
    workspace = tmp_path / "app" / "ocean"
    stage_root = workspace.parent / ".ocean-update-failure"
    candidate_workspace = stage_root / "workspace"
    profile = workspace.with_name(workspace.name + "-desktop")
    candidate_profile = stage_root / "profile"
    old_bytes, old_sha = _write_update_fixture(workspace, candidate_workspace, profile, candidate_profile)
    db = workspace / "state/data/bach.db"
    db_before = db.read_bytes()
    db_identity = db.stat().st_ino
    old_module = (workspace / "modules/wiki/module.txt").read_bytes()

    def fake_start(active_workspace, *, health_timeout):
        install, raw = ocean_lifecycle._read_json_snapshot(active_workspace / ocean_lifecycle.INSTALL_STATE)
        if install.get("desktop_package", {}).get("fingerprint") == "2" * 64:
            db.write_bytes(b"candidate startup migration then failure")
            binding = ocean_lifecycle.binding_for_runtime(install, raw, active_workspace)
            (active_workspace / ocean_lifecycle.RUNTIME_STATE).write_text(json.dumps({
                "schema": RUNTIME_SCHEMA, "instance_id": str(uuid.uuid4()),
                "status": "running", "runtime_url": "http://127.0.0.1:0", "install_binding": binding,
            }), encoding="utf-8")
            raise RuntimeError("synthetic candidate health failure")
        return {"runtime": {"instance_id": "old-instance", "url": "http://127.0.0.1:0"},
                "reused": False}

    monkeypatch.setattr(ocean_lifecycle, "_start_installed_runtime_locked", fake_start)
    def stop(workspace):
        state = json.loads((workspace / ocean_lifecycle.RUNTIME_STATE).read_text(encoding="utf-8"))
        state["status"] = "stopped"
        (workspace / ocean_lifecycle.RUNTIME_STATE).write_text(json.dumps(state), encoding="utf-8")
        return {"stopped": True}

    monkeypatch.setattr(ocean_lifecycle, "down_for_workspace", stop)
    result = desktop_update.promote_staged_generation(
        workspace=workspace, candidate_workspace=candidate_workspace, profile=profile,
        candidate_profile=candidate_profile, expected_previous_receipt_sha256=old_sha,
        start_previous_after_rollback=lambda: fake_start(workspace, health_timeout=1), health_timeout=1,
    )
    assert result["update_rolled_back"] is True
    assert (workspace / "modules/wiki/module.txt").read_bytes() == old_module
    assert (workspace / "skills/local-extra/SKILL.md").read_text(encoding="utf-8") == "user-edited existing skill"
    assert (workspace / "ocean.install.json").read_bytes() == old_bytes
    assert db.read_bytes() == db_before
    assert db.stat().st_ino == db_identity
    assert not (profile / desktop_update.JOURNAL_NAME).exists()
    assert not stage_root.exists()


def test_desktop_update_retains_candidate_when_stop_is_unconfirmed(tmp_path, monkeypatch):
    workspace = tmp_path / "app" / "ocean"
    stage_root = workspace.parent / ".ocean-update-stop-unconfirmed"
    candidate_workspace = stage_root / "workspace"
    profile = workspace.with_name(workspace.name + "-desktop")
    candidate_profile = stage_root / "profile"
    _old_bytes, old_sha = _write_update_fixture(workspace, candidate_workspace, profile, candidate_profile)

    def fake_start(active_workspace, *, health_timeout):
        install, raw = ocean_lifecycle._read_json_snapshot(active_workspace / ocean_lifecycle.INSTALL_STATE)
        binding = ocean_lifecycle.binding_for_runtime(install, raw, active_workspace)
        (active_workspace / ocean_lifecycle.RUNTIME_STATE).write_text(json.dumps({
            "schema": RUNTIME_SCHEMA, "instance_id": str(uuid.uuid4()),
            "status": "running", "runtime_url": "http://127.0.0.1:0", "install_binding": binding,
        }), encoding="utf-8")
        raise RuntimeError("synthetic start failure")

    monkeypatch.setattr(ocean_lifecycle, "_start_installed_runtime_locked", fake_start)
    monkeypatch.setattr(ocean_lifecycle, "down_for_workspace", lambda _workspace: {"stopped": False})
    with pytest.raises(desktop_update.DesktopUpdateError, match="Stop nicht"):
        desktop_update.promote_staged_generation(
            workspace=workspace, candidate_workspace=candidate_workspace, profile=profile,
            candidate_profile=candidate_profile, expected_previous_receipt_sha256=old_sha,
            start_previous_after_rollback=lambda: pytest.fail("must retain the candidate before old start"),
            health_timeout=1,
        )
    assert (workspace / "modules/wiki/module.txt").read_text(encoding="utf-8") == "new module"
    assert (profile / desktop_update.JOURNAL_NAME).is_file()
    assert list(profile.glob(".update-backup-*"))
    with pytest.raises(desktop_update.DesktopUpdateError, match="Stop-Bestätigung"):
        desktop_update.recover_interrupted_update(workspace)
    assert (workspace / "modules/wiki/module.txt").read_text(encoding="utf-8") == "new module"

    def confirmed_stop(active_workspace):
        state = json.loads((active_workspace / ocean_lifecycle.RUNTIME_STATE).read_text(encoding="utf-8"))
        state["status"] = "stopped"
        (active_workspace / ocean_lifecycle.RUNTIME_STATE).write_text(json.dumps(state), encoding="utf-8")
        return {"stopped": True}

    monkeypatch.setattr(ocean_lifecycle, "down_for_workspace", confirmed_stop)
    assert desktop_update.recover_interrupted_update(workspace) is True
    assert (workspace / "modules/wiki/module.txt").read_text(encoding="utf-8") == "old module"
    assert (workspace / "ocean.install.json").read_bytes() == _old_bytes
    assert not (profile / desktop_update.JOURNAL_NAME).exists()
