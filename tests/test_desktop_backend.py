"""Ownership checks for the packaged desktop backend bridge."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tools import desktop_backend, ocean_lifecycle
from tools.package_desktop_runtime import _keep_git_repository_after_packaging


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
