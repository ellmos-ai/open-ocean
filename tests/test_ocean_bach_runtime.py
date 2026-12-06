"""Local BACH runtime adapter contract and loopback lifecycle smoke."""

from __future__ import annotations

import json
import os
import sqlite3
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import tools.ocean_lifecycle as lifecycle
from tools.fetch_place import plan_and_fetch
from tools.ocean_lifecycle import (
    LifecycleError,
    RuntimeProvider,
    _bach_runtime_spec,
    down_for_workspace,
    lifecycle_plan,
    select_runtime_provider,
    start_installed_runtime,
    status_for_workspace,
    up_from_paths,
    _workspace_owned_path,
)


def _components(root: Path) -> tuple[RuntimeProvider, list[dict], Path]:
    module = root / "modules" / "bach"
    (module / "system" / "gui").mkdir(parents=True)
    (module / "system" / "gui" / "server.py").write_text(
        """import argparse, json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
class Handler(BaseHTTPRequestHandler):
 def do_GET(self):
  body=json.dumps({'status':'ok'}).encode()
  self.send_response(200); self.send_header('Content-Length', str(len(body)))
  self.end_headers(); self.wfile.write(body)
 def log_message(self, *_): pass
p=argparse.ArgumentParser(); p.add_argument('--host'); p.add_argument('--port', type=int)
a=p.parse_args()
# HTTPServer.server_bind resolves socket.getfqdn(host): 35 s per call on GitHub's macOS runners (measured 2026-12-05,
# T-20261205-266430447), so the 10 s health window never saw this fixture. The name is unused; skip the lookup.
class Server(ThreadingHTTPServer):
 def server_bind(self):
  import socketserver
  socketserver.TCPServer.server_bind(self); self.server_name, self.server_port = self.server_address[:2]
Server((a.host,a.port), Handler).serve_forever()
""",
        encoding="utf-8",
    )
    (module / "system" / "gui" / "kit_manifest.json").write_text(json.dumps({
        "schema": "ellmos-system-gui.kit-manifest.v1",
        "pinned_source_commit": "a" * 40,
        "version": "0.2.42",
        "dist_manifest_schema": "ellmos-system-gui.dist.v1",
        "expected_page_count": 1,
        "release_archive": "fixture.zip",
        "release_archive_sha256": "b" * 64,
    }), encoding="utf-8")
    gui_root = root / "modules" / "ellmos-system-gui"
    (gui_root / "dist").mkdir(parents=True)
    provider = RuntimeProvider(
        id="bach",
        ref="module:bach",
        local_path=module,
        entrypoints={"service": "gui.server"},
        package="bach",
        detail={"catalog_id": "bach"},
    )
    components = [
        {
            "ref": "module:bach",
            "kind": "module",
            "status": "resolved",
            "detail": {
                "catalog_id": "bach",
                "local_path": str(module),
                "provides": ["runtime.host"],
                "entrypoints": {"service": "gui.server"},
                "binding": {
                    "catalog_id": "bach",
                    "repository": "https://example.invalid/bach.git",
                    "commit": "c" * 40,
                    "placement_id": "bach",
                    "required_provides": ["runtime.host"],
                    "provider_manifest": "ellmos-module.v2.json",
                    "provider_verified": True,
                    "verification": {
                        "head": "c" * 40,
                        "repository": "https://example.invalid/bach.git",
                        "provider_id": "bach",
                        "verified_provides": ["runtime.host"],
                        "manifest": str(module / "ellmos-module.v2.json"),
                    },
                },
            },
        },
        {
            "ref": "module:ellmos-system-gui",
            "kind": "module",
            "status": "resolved",
            "detail": {
                "catalog_id": "ellmos-system-gui",
                "local_path": str(gui_root),
                "provides": ["shared-gui.host"],
                "source_commit": "a" * 40,
                "archive_sha256": "b" * 64,
            },
        },
    ]
    return provider, components, gui_root


@pytest.mark.parametrize("failure", ["lookup", "relative-home", "uid-mismatch", "redirected-home", "redirected-gate", "file-gate"])
def test_bach_mac_host_inference_path_fails_closed(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(lifecycle.sys, "platform", "darwin")
    monkeypatch.setattr(lifecycle.os, "getuid", lambda: 501, raising=False)
    home = tmp_path / "effective-home"
    home.mkdir()
    uid = 501
    pw_dir = str(home)
    if failure == "lookup":
        def getpwuid(_):
            raise KeyError("missing-account")
    elif failure == "relative-home":
        def getpwuid(_):
            return SimpleNamespace(pw_uid=uid, pw_dir="relative/home")
    elif failure == "uid-mismatch":
        def getpwuid(_):
            return SimpleNamespace(pw_uid=uid + 1, pw_dir=pw_dir)
    elif failure == "redirected-home":
        redirect = tmp_path / "home-redirect"
        try:
            redirect.symlink_to(home, target_is_directory=True)
        except OSError:
            pytest.skip("symbolic links are unavailable in this test workspace")
        def getpwuid(_):
            return SimpleNamespace(pw_uid=uid, pw_dir=str(redirect))
    elif failure == "redirected-gate":
        outside = tmp_path / "outside-bach-state"
        outside.mkdir()
        (home / ".bach").symlink_to(outside, target_is_directory=True)
        def getpwuid(_):
            return SimpleNamespace(pw_uid=uid, pw_dir=pw_dir)
    else:
        (home / ".bach").write_text("not a directory", encoding="utf-8")
        def getpwuid(_):
            return SimpleNamespace(pw_uid=uid, pw_dir=pw_dir)
    monkeypatch.setattr(lifecycle, "pwd", SimpleNamespace(getpwuid=getpwuid))
    with pytest.raises(LifecycleError, match="macOS-Hostpfad.*nicht sicher ermittelbar"):
        lifecycle._bach_host_inference_dir()


def test_bach_non_macos_host_inference_path_is_unset(monkeypatch):
    monkeypatch.setattr(lifecycle.sys, "platform", "win32")
    monkeypatch.setattr(lifecycle, "pwd", None)
    assert lifecycle._bach_host_inference_dir() is None


@pytest.mark.parametrize("host_platform", ["win32", "darwin"])
@pytest.mark.parametrize("with_control", [False, True])
@pytest.mark.parametrize(("linked_python", "isolated"), [(False, False), (True, False), (False, True)])
def test_bach_adapter_requires_declared_server_and_verified_shared_gui(
    tmp_path, monkeypatch, linked_python, isolated, with_control, host_platform,
):
    # The generated child contract must remain isolated even when the Ocean
    # process itself has a different BACH role in its ambient environment.
    monkeypatch.setenv("BACH_MODE", "worker")
    monkeypatch.setenv("BACH_OCEAN_CODE_ROOT", "untrusted-ambient-ocean-root")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    host_home = tmp_path / "effective-account-home"
    if host_platform == "darwin":
        host_home.mkdir()
        monkeypatch.setattr(lifecycle, "pwd", SimpleNamespace(
            getpwuid=lambda uid: SimpleNamespace(pw_uid=uid, pw_dir=str(host_home)),
        ))
        monkeypatch.setattr(lifecycle.os, "getuid", lambda: 501, raising=False)
    provider, components, gui_root = _components(workspace)
    import_roots = [str((workspace / "modules" / "bach" / "system").resolve())]
    fetch_receipts = []
    if with_control:
        binding = components[0]["detail"]["binding"]
        binding["required_provides"].append("bach.control.local")
        binding["verification"]["verified_provides"].append("bach.control.local")
        task_master = (workspace / "modules" / "task-master").resolve()
        package = task_master / "taskplan"
        package.mkdir(parents=True)
        (package / "__init__.py").touch()
        (package / "worker_selection.py").touch()
        repository = "https://example.invalid/task-master.git"
        checkout_proof = {"head": "d" * 40, "repository": repository, "workspace_path": str(task_master),
                          "git_root": str(task_master), "clean": "true"}
        components.append({"ref": "module:task-master", "kind": "module", "status": "resolved",
                           "detail": {"catalog_id": "task-master", "local_path": str(task_master),
                                      "repository": repository}})
        fetch_receipts.append({"ref": "module:task-master", "action": "fetched",
                               "detail": {"sha": "d" * 40, "verification": checkout_proof}})

        def verify_task_master(path, root, module, remote, sha):
            assert (path, root, module, remote, sha) == (task_master, workspace, "task-master", repository, "d" * 40)
            return checkout_proof

        monkeypatch.setattr(lifecycle, "verify_fetched_workspace_module", verify_task_master)
        import_roots.append(str(task_master))
    else:
        # A catalog claim alone cannot enable a runtime feature on an older pin.
        components[0]["detail"]["provides"].append("bach.control.local")
    calls = []
    python_executable = Path(sys.executable)
    if linked_python:
        link = tmp_path / "venv-python"
        try:
            link.symlink_to(python_executable)
        except OSError:
            pytest.skip("symbolic links are unavailable in this test workspace")
        python_executable = link
    monkeypatch.setattr(lifecycle, "sys", SimpleNamespace(
        executable=str(python_executable), flags=SimpleNamespace(isolated=isolated), platform=host_platform,
    ))

    def verify(path, commit, digest):
        calls.append((path, commit, digest))
        return SimpleNamespace(installed_verified=True)

    monkeypatch.setattr(lifecycle, "verify_installed_gui", verify)
    monkeypatch.setattr(lifecycle, "verify_bound_provider", lambda path, binding: binding["verification"])
    monkeypatch.setattr(lifecycle, "_validate_bach_dependencies", lambda *_: None)
    monkeypatch.setattr(lifecycle, "_bootstrap_bach_database", lambda **_: False)
    spec = _bach_runtime_spec(
        provider, components, workspace, workspace / "manifest.json", "127.0.0.1", 8123,
        fetch_receipts=fetch_receipts,
    )

    assert calls == [(gui_root, "a" * 40, "b" * 64)]
    assert spec["runtime_id"] == "bach"
    assert spec["command"][0] == str(python_executable)
    expected_args = ["--host", "127.0.0.1", "--port", "8123"]
    if with_control:
        expected_args.append("--with-control")
    assert spec["command"][-len(expected_args):] == expected_args
    if isolated:
        assert spec["command"][1] == "-c"
        assert 'runpy.run_module("gui.server"' in spec["command"][2]
        assert json.loads(spec["command"][3]) == import_roots
    else:
        assert spec["command"][1:3] == ["-m", "gui.server"]
    assert spec["cwd"] == str(workspace.resolve())
    assert spec["bind"] == {"host": "127.0.0.1", "port": 8123}
    assert spec["health_url"] == "http://127.0.0.1:8123/api/health"
    for key in (
        "BACH_DB", "BACH_LOCAL_DIR", "BACH_BACKUPS_DIR", "BACH_SLOTS_CONFIG_PATH",
        "BACH_CATALOG_AI_ROOT", "BACH_CATALOG_SKILLS_REGISTRY", "BACH_CATALOG_GITHUBBOT_CONFIG",
        "BACH_CATALOG_SYNC_ROOT", "BACH_DATA_DIR", "BACH_RUNTIME_DIR", "ELLMOS_MODULES_ROOT",
        "ELLMOS_SKILLS_REPO", "REPOS_ROOT", "HOME", "USERPROFILE", "OneDrive",
        "TEMP", "TMP", "TMPDIR",
    ):
        assert Path(spec["env"][key]).resolve().is_relative_to((workspace / "state").resolve())
    assert Path(spec["env"]["ELLMOS_SYSTEM_GUI_DIST"]).resolve().is_relative_to(workspace.resolve())
    assert spec["env"]["BACH_IDLE_WORKER"] == "0"
    assert spec["env"]["BACH_MODE"] == "isolated"
    assert spec["env"]["PYTHONPATH"] == os.pathsep.join(import_roots)
    assert spec["env"]["BACH_ALLOW_ONEDRIVE_DB_FALLBACK"] == "0"
    assert spec["env"]["BACH_CONTROL_HOST"] == "127.0.0.1"
    assert spec["env"]["BACH_CONTROL_PORT"] == "0"
    if host_platform == "darwin":
        host_inference_dir = Path(spec["env"]["BACH_HOST_INFERENCE_DIR"])
        assert host_inference_dir == host_home / ".bach" / "runtime" / "local-inference"
        assert host_inference_dir.is_absolute()
        assert not host_inference_dir.resolve(strict=False).is_relative_to((workspace / "state").resolve())
        assert Path(spec["env"]["HOME"]) == (workspace / "state" / "home").resolve()
        assert not (host_home / ".bach").exists(), "building the runtime spec must not create host state"
    else:
        assert "BACH_HOST_INFERENCE_DIR" not in spec["env"]
    assert spec["env"]["BACH_OCEAN_INSTALL_WORKSPACE"] == str(workspace.resolve())
    assert json.loads(spec["env"]["BACH_SKILLS_ROOTS"]) == [str((workspace / "skills").resolve())]
    assert Path(spec["env"]["HOME"]) == (workspace / "state" / "home").resolve()
    assert "BACH_USER_SKILLS_ROOT" not in spec["env"]
    assert spec["env"]["BACH_OCEAN_CODE_ROOT"] == str(Path(lifecycle.__file__).resolve().parents[1])
    assert spec["inherit_env"] is False
    assert spec["env"]["ELLMOS_SYSTEM_GUI_DIST"] == str((gui_root / "dist").resolve())
    assert "BACH_HARVEST_LOCK_SCAN" not in spec["env"]
    assert "BACH_LOCK_ROOTS_FILE" not in spec["env"]
    assert not (workspace / "state" / "runtime" / "lock-roots.json").exists()
    assert str(Path.home() / "OneDrive").casefold() not in json.dumps(spec).casefold()

    # The additional source is limited to the canonical workspace path; a
    # symlink or other redirection must fail closed during runtime setup.
    skills_path = workspace.resolve() / "skills"
    redirected = tmp_path / "redirected-skills"
    redirected.mkdir()
    resolve = Path.resolve

    def redirect_skills(path, *, strict=False):
        if path == skills_path:
            return redirected
        return resolve(path, strict=strict)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "resolve", redirect_skills)
        with pytest.raises(LifecycleError, match="BACH workspace skills"):
            _bach_runtime_spec(
                provider, components, workspace, workspace / "manifest.json", "127.0.0.1", 8123,
                fetch_receipts=fetch_receipts,
            )

    plan = lifecycle_plan({"components": components, "composition": {"id": "fixture-bach"}})
    assert plan["runtime"]["id"] == "bach"
    assert plan["readiness"]["runtime_host"] is True
    if with_control:
        fetch_receipts[0]["detail"]["verification"] = {**checkout_proof, "head": "e" * 40}
        with pytest.raises(LifecycleError, match="Task-Master-Paket ist lokal nicht mehr verifizierbar"):
            _bach_runtime_spec(
                provider, components, workspace, workspace / "manifest.json", "127.0.0.1", 8123,
                fetch_receipts=fetch_receipts,
            )
    mismatched = json.loads(json.dumps(components))
    mismatched[1]["detail"]["source_commit"] = "c" * 40
    with pytest.raises(LifecycleError, match="GUI-Kit-Pin und OCEAN-GUI-Archiv-Pin"):
        _bach_runtime_spec(provider, mismatched, workspace, workspace / "manifest.json", "127.0.0.1", 8123)
    monkeypatch.setattr(lifecycle, "verify_installed_gui", lambda *_: SimpleNamespace(installed_verified=False))
    with pytest.raises(LifecycleError, match="GUI-Distribution fehlt"):
        _bach_runtime_spec(provider, components, workspace, workspace / "manifest.json", "127.0.0.1", 8123)

    provider = RuntimeProvider(**{**provider.__dict__, "entrypoints": {"service": "arbitrary shell command"}})
    with pytest.raises(LifecycleError, match="Service `gui.server` deklarieren"):
        _bach_runtime_spec(provider, components, workspace, workspace / "manifest.json", "127.0.0.1", 8123)
    provider = RuntimeProvider(**{**provider.__dict__, "entrypoints": {"service": "gui.server"}})
    with pytest.raises(LifecycleError, match="ausschließlich an 127.0.0.1"):
        _bach_runtime_spec(provider, components, workspace, workspace / "manifest.json", "0.0.0.0", 8123)


def test_hook_import_pair_resolves_without_task_master(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    modules = workspace / "modules"
    workflow = modules / "WORKFLOWHOOKER"
    hook_master = modules / "hook-master"
    (workflow / "workflowhooker").mkdir(parents=True)
    (workflow / "workflowhooker" / "__init__.py").touch()
    (workflow / "workflowhooker" / "cli.py").touch()
    (hook_master / "src" / "hook_master").mkdir(parents=True)
    (hook_master / "src" / "hook_master" / "__init__.py").touch()
    repository_urls = {
        "module:WORKFLOWHOOKER": "https://example.invalid/workflowhooker.git",
        "module:hook-master": "https://example.invalid/hook-master.git",
    }
    components = [
        {"ref": ref, "kind": "module", "status": "resolved", "detail": {
            "catalog_id": catalog_id, "local_path": str(path), "repository": repository_urls[ref],
        }}
        for ref, catalog_id, path in (
            ("module:WORKFLOWHOOKER", "WORKFLOWHOOKER", workflow),
            ("module:hook-master", "hook-master", hook_master),
        )
    ]
    proofs = {}
    receipts = []
    for ref, path, sha in (
        ("module:WORKFLOWHOOKER", workflow, "a" * 40),
        ("module:hook-master", hook_master, "b" * 40),
    ):
        proof = {"head": sha, "repository": repository_urls[ref], "workspace_path": str(path),
                 "git_root": str(path), "clean": "true"}
        proofs[ref] = proof
        receipts.append({"ref": ref, "action": "fetched", "detail": {"sha": sha, "verification": proof}})

    def verify(path, root, catalog_id, remote, sha):
        ref = "module:WORKFLOWHOOKER" if catalog_id == "WORKFLOWHOOKER" else "module:hook-master"
        assert root == workspace
        assert remote == repository_urls[ref]
        assert sha == proofs[ref]["head"]
        assert path == (workflow if ref == "module:WORKFLOWHOOKER" else hook_master)
        return proofs[ref]

    monkeypatch.setattr(lifecycle, "verify_fetched_workspace_module", verify)
    roots = lifecycle._bach_import_roots(tmp_path, workspace, components, receipts)
    assert roots == [str(tmp_path), str(workflow), str(hook_master / "src")]

def test_bach_state_paths_reject_workspace_symlink_escape(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    redirected = workspace / "state" / "data" / "bach.db"
    real_resolve = Path.resolve

    def resolve_with_redirect(path, *, strict=False):
        if path == redirected:
            return outside / "state" / "data" / "bach.db"
        return real_resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_with_redirect)

    with pytest.raises(LifecycleError, match="außerhalb des isolierten Workspace"):
        _workspace_owned_path(workspace, redirected, "BACH database")


def test_bach_database_bootstrap_leaves_existing_database_untouched(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    data_root = workspace / "state" / "data"
    data_root.mkdir(parents=True)
    db_path = data_root / "bach.db"
    db_path.write_bytes(b"existing-user-db-sentinel")
    before = db_path.read_bytes()
    home = workspace / "state" / "home"
    home.mkdir()

    assert lifecycle._bootstrap_bach_database(
        python_executable=Path(sys.executable),
        workspace_root=workspace,
        system_root=workspace / "modules" / "bach" / "system",
        data_root=data_root,
        runtime_env={"BACH_DB": str(db_path), "BACH_MODE": "isolated", "HOME": str(home), "USERPROFILE": str(home)},
    ) is False
    assert db_path.read_bytes() == before
    assert not (home / ".bach" / "worker_repo_registry.v1.json").exists()
    assert not list(data_root.glob(".bach-db-bootstrap-*"))


@pytest.mark.parametrize("existing_registry, fail_publication", [(False, False), (True, False), (False, True)])
def test_fresh_isolated_bach_bootstraps_empty_worker_registry(
    tmp_path, monkeypatch, existing_registry, fail_publication,
):
    workspace = tmp_path / "workspace"
    data_root = workspace / "state" / "data"
    data_root.mkdir(parents=True)
    system_root = workspace / "modules" / "bach" / "system"
    system_root.mkdir(parents=True)
    home = workspace / "state" / "home"
    home.mkdir()
    registry = home / ".bach" / "worker_repo_registry.v1.json"
    db_path = data_root / "bach.db"
    if existing_registry:
        registry.parent.mkdir(mode=0o700)
        registry.write_bytes(b"existing-registry-sentinel")

    def create_staged_db(*args, **kwargs):
        staged = Path(kwargs["env"]["BACH_DB"])
        staged.write_bytes(b"fresh-staged-bach-db")
        return subprocess.CompletedProcess(args[0], 0, "", "")

    def publish(source, target):
        if target == db_path and fail_publication:
            raise OSError("synthetic database publish failure")
        return native_link(source, target)

    native_link = os.link
    monkeypatch.setattr(lifecycle.os, "link", publish)
    monkeypatch.setattr(lifecycle, "_restrict_to_current_user_windows", lambda _path: None)
    monkeypatch.setattr(lifecycle.subprocess, "run", create_staged_db)

    def bootstrap():
        return lifecycle._bootstrap_bach_database(
            python_executable=Path(sys.executable),
            workspace_root=workspace,
            system_root=system_root,
            data_root=data_root,
            runtime_env={"BACH_DB": str(db_path), "BACH_MODE": "isolated", "HOME": str(home), "USERPROFILE": str(home)},
        )

    if fail_publication:
        with pytest.raises(LifecycleError, match="atomar ohne Überschreiben"):
            bootstrap()
        assert not db_path.exists()
        assert not registry.exists()
    else:
        assert bootstrap() is True
        if existing_registry:
            assert registry.read_bytes() == b"existing-registry-sentinel"
        else:
            assert json.loads(registry.read_text(encoding="utf-8")) == {
                "schema": "bach.worker-repo-registry.v1", "repositories": {}, "tasks": {},
            }
        assert db_path.read_bytes() == b"fresh-staged-bach-db"
    assert not list(data_root.glob(".bach-db-bootstrap-*"))


def test_bach_database_bootstrap_rejects_non_regular_existing_path(tmp_path):
    workspace = tmp_path / "workspace"
    data_root = workspace / "state" / "data"
    data_root.mkdir(parents=True)
    (data_root / "bach.db").mkdir()

    with pytest.raises(LifecycleError, match="keine reguläre Datei"):
        lifecycle._bootstrap_bach_database(
            python_executable=Path(sys.executable),
            workspace_root=workspace,
            system_root=workspace / "modules" / "bach" / "system",
            data_root=data_root,
            runtime_env={"BACH_DB": str(data_root / "bach.db")},
        )


@pytest.mark.parametrize(
    ("failure_kind", "diagnostic"),
    [("timeout", "Zeitlimit von 60 Sekunden"), ("os_error", "Systemfehler 13"),
     ("windows_error", "Windows-Fehler 193"), ("unknown_os_error", "Betriebssystemfehler")],
)
def test_bach_database_bootstrap_distinguishes_process_failures_and_allows_retry(
    tmp_path, monkeypatch, failure_kind, diagnostic
):
    workspace = tmp_path / "workspace"
    data_root = workspace / "state" / "data"
    system_root = workspace / "modules" / "bach" / "system"
    home = workspace / "state" / "home"
    for path in (data_root, system_root, home):
        path.mkdir(parents=True, exist_ok=True)
    db_path = data_root / "bach.db"
    registry = home / ".bach" / "worker_repo_registry.v1.json"
    hidden_diagnostic = "secret fixture path"
    if failure_kind == "timeout":
        failure = subprocess.TimeoutExpired([hidden_diagnostic], 60)
    elif failure_kind == "unknown_os_error":
        failure = OSError(hidden_diagnostic)
    else:
        failure = OSError(13, hidden_diagnostic)
        if failure_kind == "windows_error":
            failure.winerror = 193

    def fail_bootstrap(*args, **kwargs):
        assert kwargs["timeout"] == 60
        Path(kwargs["env"]["BACH_DB"]).write_bytes(b"incomplete local database")
        raise failure

    arguments = dict(python_executable=Path(sys.executable), workspace_root=workspace,
                     system_root=system_root, data_root=data_root,
                     runtime_env={"BACH_DB": str(db_path), "BACH_MODE": "isolated",
                                  "HOME": str(home), "USERPROFILE": str(home)})
    monkeypatch.setattr(lifecycle.subprocess, "run", fail_bootstrap)
    with pytest.raises(LifecycleError, match=diagnostic) as caught:
        lifecycle._bootstrap_bach_database(**arguments)
    assert caught.value.__cause__ is failure
    assert hidden_diagnostic not in str(caught.value)
    assert not db_path.exists()
    assert not registry.exists()
    assert not list(data_root.glob(".bach-db-bootstrap-*"))

    def valid_bootstrap(*args, **kwargs):
        Path(kwargs["env"]["BACH_DB"]).write_bytes(b"fresh-staged-bach-db")
        return subprocess.CompletedProcess(args[0], 0, "", "")

    monkeypatch.setattr(lifecycle.subprocess, "run", valid_bootstrap)
    monkeypatch.setattr(lifecycle, "_restrict_to_current_user_windows", lambda _path: None)
    assert lifecycle._bootstrap_bach_database(**arguments) is True
    assert db_path.read_bytes() == b"fresh-staged-bach-db"
    assert json.loads(registry.read_text(encoding="utf-8"))["tasks"] == {}
    assert not list(data_root.glob(".bach-db-bootstrap-*"))


def test_bach_database_bootstrap_failure_cleans_staging_and_publishes_nothing(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    data_root = workspace / "state" / "data"
    data_root.mkdir(parents=True)
    system_root = workspace / "modules" / "bach" / "system"
    system_root.mkdir(parents=True)

    def fail_bootstrap(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 17, "", "synthetic bootstrap failure")

    monkeypatch.setattr(lifecycle.subprocess, "run", fail_bootstrap)
    with pytest.raises(LifecycleError, match="synthetic bootstrap failure"):
        lifecycle._bootstrap_bach_database(
            python_executable=Path(sys.executable),
            workspace_root=workspace,
            system_root=system_root,
            data_root=data_root,
            runtime_env={"BACH_DB": str(data_root / "bach.db")},
        )
    assert not (data_root / "bach.db").exists()
    assert not list(data_root.glob(".bach-db-bootstrap-*"))


def test_bach_database_bootstrap_cleanup_warning_preserves_original_failure(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    data_root = workspace / "state" / "data"
    data_root.mkdir(parents=True)
    system_root = workspace / "modules" / "bach" / "system"
    system_root.mkdir(parents=True)
    monkeypatch.setattr(
        lifecycle.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 17, "", "synthetic bootstrap failure"),
    )
    real_rmtree = lifecycle.shutil.rmtree

    def cleanup_then_report_error(path):
        real_rmtree(path)
        raise OSError("synthetic cleanup warning")

    monkeypatch.setattr(lifecycle.shutil, "rmtree", cleanup_then_report_error)
    with pytest.warns(RuntimeWarning, match="ursprüngliche Fehler bleibt maßgeblich"):
        with pytest.raises(LifecycleError, match="synthetic bootstrap failure"):
            lifecycle._bootstrap_bach_database(
                python_executable=Path(sys.executable),
                workspace_root=workspace,
                system_root=system_root,
                data_root=data_root,
                runtime_env={"BACH_DB": str(data_root / "bach.db")},
            )
    assert not list(data_root.glob(".bach-db-bootstrap-*"))
    assert not (data_root / "bach.db").exists()


def test_bach_database_bootstrap_cleanup_failure_reports_published_database(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    data_root = workspace / "state" / "data"
    data_root.mkdir(parents=True)
    system_root = workspace / "modules" / "bach" / "system"
    system_root.mkdir(parents=True)

    def create_valid_staged_db(*args, **kwargs):
        staged = Path(kwargs["env"]["BACH_DB"])
        with sqlite3.connect(staged) as conn:
            conn.execute("CREATE TABLE fixture (id INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE _migrations (filename TEXT PRIMARY KEY)")
        return subprocess.CompletedProcess(args[0], 0, "", "")

    monkeypatch.setattr(lifecycle.subprocess, "run", create_valid_staged_db)
    real_rmtree = lifecycle.shutil.rmtree

    def cleanup_then_report_error(path):
        real_rmtree(path)
        raise OSError("synthetic cleanup warning after publication")

    monkeypatch.setattr(lifecycle.shutil, "rmtree", cleanup_then_report_error)
    final_path = data_root / "bach.db"
    with pytest.raises(LifecycleError, match="vollständig veröffentlicht"):
        lifecycle._bootstrap_bach_database(
            python_executable=Path(sys.executable),
            workspace_root=workspace,
            system_root=system_root,
            data_root=data_root,
            runtime_env={"BACH_DB": str(final_path)},
        )
    assert final_path.is_file()
    with sqlite3.connect(final_path) as conn:
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_bach_database_bootstrap_no_replace_preserves_concurrent_creator(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    data_root = workspace / "state" / "data"
    data_root.mkdir(parents=True)
    system_root = workspace / "modules" / "bach" / "system"
    system_root.mkdir(parents=True)
    final_path = data_root / "bach.db"
    sentinel = b"concurrent-creator-db"

    def create_final_during_bootstrap(*args, **kwargs):
        env = kwargs["env"]
        staged = Path(env["BACH_DB"])
        staged.write_bytes(b"staged-bootstrap-db")
        final_path.write_bytes(sentinel)
        return subprocess.CompletedProcess(args[0], 0, "", "")

    monkeypatch.setattr(lifecycle.subprocess, "run", create_final_during_bootstrap)
    with pytest.raises(LifecycleError, match="anderweitig angelegt"):
        lifecycle._bootstrap_bach_database(
            python_executable=Path(sys.executable),
            workspace_root=workspace,
            system_root=system_root,
            data_root=data_root,
            runtime_env={"BACH_DB": str(final_path)},
        )
    assert final_path.read_bytes() == sentinel
    assert not list(data_root.glob(".bach-db-bootstrap-*"))


def test_cold_plan_reports_bound_bach_as_planned_without_readiness(tmp_path):
    workspace = tmp_path / "workspace"
    repository = "file:///fixtures/bach.git"
    commit = "c" * 40
    components = [{
        "ref": "module:bach",
        "kind": "module",
        "status": "unresolved",
        "requirement": "required",
        "detail": {
            "catalog_id": "bach",
            "source_type": "git-repository",
            "repository": repository,
            "provides": ["runtime.host"],
            "entrypoints": {"service": "gui.server"},
            "catalog_repository_matches_binding": True,
            "binding": {
                "catalog_id": "bach",
                "repository": repository,
                "commit": commit,
                "placement_id": "bach",
                "required_provides": ["runtime.host"],
                "provider_manifest": "ellmos-module.v2.json",
                "provider_verified": False,
            },
        },
    }]
    transaction = {
        "components": components,
        "composition": {"id": "fixture", "mode": "system-manifest", "schema": "ellmos.system.v1"},
        "fetch": [{
            "ref": "module:bach",
            "action": "planned",
            "detail": {
                "pin_source": "component-binding",
                "catalog_id": "bach",
                "placement_id": "bach",
                "sha": commit,
                "repository": repository,
                "dest": str(workspace / "modules" / "bach"),
            },
        }],
    }

    plan = lifecycle_plan(transaction, allow_planned_runtime=True, workspace=workspace)

    assert plan["runtime"]["id"] == "bach"
    assert plan["runtime"]["status"] == "planned"
    assert plan["runtime"]["source_pin"] == {
        "repository": repository,
        "commit": commit,
        "provider_manifest": "ellmos-module.v2.json",
        "verified": False,
    }
    assert plan["readiness"]["runtime_host"] is False
    assert plan["readiness"]["runtime_host_status"] == "planned"
    assert plan["readiness"]["full_composition"] is False
    assert "module:bach" in plan["readiness"]["required_components_missing"]
    assert not (workspace / "modules" / "bach").exists()

    transaction["fetch"][0]["detail"]["sha"] = "d" * 40
    with pytest.raises(LifecycleError, match="stimmt nicht exakt"):
        lifecycle_plan(transaction, allow_planned_runtime=True, workspace=workspace)


def test_bach_becomes_resolved_only_after_exact_workspace_fetch(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()

    def git(*args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)

    git("init", "-q", cwd=origin)
    (origin / "ellmos-module.v2.json").write_text(json.dumps({
        "schema": "ellmos.module.v2",
        "id": "bach",
        "provides": ["runtime.host"],
    }), encoding="utf-8")
    git("add", "ellmos-module.v2.json", cwd=origin)
    git("-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-q", "-m", "provider", cwd=origin)
    pin = git("rev-parse", "HEAD", cwd=origin).stdout.strip()
    (origin / "foreign-marker.txt").write_text("leave this workspace module alone\n", encoding="utf-8")
    git("add", "foreign-marker.txt", cwd=origin)
    git("-c", "user.email=test@example.invalid", "-c", "user.name=Test", "commit", "-q", "-m", "later", cwd=origin)

    repository = origin.as_uri()
    catalog = tmp_path / "modules.json"
    catalog.write_text(json.dumps({"modules": [{"id": "bach"}]}), encoding="utf-8")

    def component():
        return SimpleNamespace(
            ref="module:bach",
            kind="module",
            status="unresolved",
            requirement="required",
            detail={
                "catalog_id": "bach",
                "source_type": "git-repository",
                "repository": repository,
                "provides": [],
                "entrypoints": {"service": "gui.server"},
                "binding": {
                    "catalog_id": "bach",
                    "repository": repository,
                    "commit": pin,
                    "placement_id": "bach",
                    "required_provides": ["runtime.host"],
                    "provider_manifest": "ellmos-module.v2.json",
                    "provider_verified": False,
                },
            },
        )

    workspace = tmp_path / "workspace"
    planned_component = component()
    planned = plan_and_fetch([planned_component], catalog, workspace, apply=False)
    assert planned[0].action == "planned"
    assert planned_component.status == "unresolved"
    assert not (workspace / "modules" / "bach").exists()

    placed_component = component()
    placed = plan_and_fetch([placed_component], catalog, workspace, apply=True)
    assert placed[0].action == "fetched"
    assert placed_component.status == "resolved"
    assert placed_component.detail["binding"]["provider_verified"] is True
    provider = select_runtime_provider([{
        "ref": placed_component.ref,
        "kind": placed_component.kind,
        "status": placed_component.status,
        "detail": placed_component.detail,
    }])
    assert provider.id == "bach"
    assert provider.local_path == (workspace / "modules" / "bach").resolve()
    assert git("rev-parse", "HEAD", cwd=provider.local_path).stdout.strip() == pin

    foreign_workspace = tmp_path / "foreign-workspace"
    foreign_dest = foreign_workspace / "modules" / "bach"
    foreign_dest.parent.mkdir(parents=True)
    git("clone", "-q", str(origin), str(foreign_dest), cwd=tmp_path)
    foreign_component = component()
    rejected = plan_and_fetch([foreign_component], catalog, foreign_workspace, apply=True)
    assert rejected[0].action == "failed"
    assert foreign_component.status == "unresolved"
    assert (foreign_dest / "foreign-marker.txt").read_text(encoding="utf-8") == "leave this workspace module alone\n"


def test_missing_bach_web_dependencies_fail_before_runtime_launch(tmp_path):
    with patch.object(lifecycle.subprocess, "run") as run:
        run.return_value.returncode = 1
        run.return_value.stderr = "ModuleNotFoundError: No module named 'httpx'"
        with pytest.raises(LifecycleError, match="geprüfte FastAPI-/HTTPX-/Uvicorn-Abhängigkeiten"):
            lifecycle._validate_bach_dependencies(
                Path(sys.executable), tmp_path, {"HOME": str(tmp_path / "home")},
            )
    command = run.call_args.args[0]
    assert command[0] == sys.executable
    assert command[2] == "import fastapi, httpx, uvicorn"


@pytest.mark.slow
def test_bach_runtime_runs_and_stops_through_workspace_control(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("BACH_HARVEST_LOCK_SCAN", "C:/ambient/lock_scan.py")
    monkeypatch.setenv("BACH_LOCK_SCAN", "C:/ambient/generic-lock-scan.py")
    modules_catalog = workspace / "modules.json"
    modules_catalog.write_text(json.dumps({"modules": [
        {
            "id": "bach", "display_name": "BACH", "description": "Public BACH",
            "version": "1.0", "category": "infrastructure", "status": "active",
            "visibility": "public", "commit_sha": "c" * 40,
            "source_of_truth": {
                "repository": "file:///C:/Users/User/AppData/Local/Temp/private-mirror/bach.git",
            },
            "provides": ["runtime.host"],
        },
        {
            "id": "private-helper", "display_name": "Private Helper",
            "visibility": "private", "commit_sha": "d" * 40,
            "source_of_truth": {"repository": "https://github.com/acme/private.git"},
        },
    ]}), encoding="utf-8")
    _provider, components, _gui_root = _components(workspace)
    lock_master = workspace / "modules" / "lock-master"
    lock_master.mkdir(parents=True)
    example_roots = {
        "_comment": "Fixture with deliberately foreign defaults that must not be copied.",
        "default_max_depth": 4,
        "shallow_depth": 2,
        "skip_dirs": [".git", "node_modules"],
        "roots": [{"path": "C:/ambient/foreign-root"}],
        "caches": [{"name": "foreign", "path": "C:/ambient/foreign-cache.md"}],
        "twin_resolution": {"clone_roots": ["C:/ambient/foreign-clones"]},
    }
    for relative in (
        "lock_scan.py", "pure-locking/lock_scan.py", "pure-locking/lock_utils.py",
        "pure-locking/lock_roots.example.json",
    ):
        target = lock_master / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        content = json.dumps(example_roots) + "\n" if relative.endswith("lock_roots.example.json") else "{}\n"
        target.write_text(content, encoding="utf-8")
    lock_repo = "https://github.com/open201miles/lock-master.git"
    lock_sha = "e" * 40
    lock_proof = {"head": lock_sha, "repository": lock_repo, "workspace_path": str(lock_master),
                  "git_root": str(lock_master), "clean": "true"}
    components.append({"ref": "module:lock-master", "kind": "module", "status": "resolved",
                       "detail": {"catalog_id": "lock-master", "local_path": str(lock_master),
                                  "repository": lock_repo}})
    fetch_receipt = {"ref": "module:lock-master", "action": "fetched",
                     "detail": {"sha": lock_sha, "verification": lock_proof}}
    monkeypatch.setattr(lifecycle, "verify_fetched_workspace_module", lambda *args: lock_proof)
    monkeypatch.setattr(lifecycle, "verify_installed_gui", lambda *_: SimpleNamespace(installed_verified=True))
    monkeypatch.setattr(lifecycle, "verify_bound_provider", lambda path, binding: binding["verification"])
    monkeypatch.setattr(lifecycle, "_validate_bach_dependencies", lambda *_: None)
    monkeypatch.setattr(lifecycle, "_bootstrap_bach_database", lambda **_: False)
    port_sock = socket.socket()
    port_sock.bind(("127.0.0.1", 0))
    port = port_sock.getsockname()[1]
    port_sock.close()

    transaction = {
        "composition": {"id": "fixture-bach", "mode": "test", "schema": "fixture"},
        "components": components,
        "fetch": [fetch_receipt],
    }
    monkeypatch.setattr(lifecycle, "run_transaction", lambda **_kwargs: transaction)
    try:
        up = up_from_paths(
            bundles_root=workspace / "bundles",
            system_manifest=workspace / "system.json",
            modules_catalog=modules_catalog,
            skills_registry=workspace / "skills.json",
            workspace=workspace,
            host="127.0.0.1",
            port=port,
            health_timeout=10,
        )
    except LifecycleError:
        # A failed start otherwise only names the log paths, which vanish with the CI runner.
        for name in ("supervisor.log", "runtime.log"):
            log = workspace / "logs" / name
            print(f"--- {name} ---\n" + (log.read_text(encoding="utf-8", errors="replace")[-4000:]
                                       if log.is_file() else "<missing>"))
        raise
    try:
        spec = json.loads((workspace / "ocean.runtime-spec.json").read_text(encoding="utf-8"))
        assert up["runtime"]["id"] == "bach"
        assert up["runtime"]["status"] == "running"
        assert spec["bind"] == {"host": "127.0.0.1", "port": port}
        assert Path(spec["env"]["BACH_DB"]).is_relative_to(workspace / "state")
        assert spec["env"]["BACH_HARVEST_LOCK_SCAN"] == str(lock_master / "lock_scan.py")
        roots_path = Path(spec["env"]["BACH_LOCK_ROOTS_FILE"])
        expected_state = (workspace / "state").resolve()
        assert roots_path == workspace / "state" / "runtime" / "lock-roots.json"
        roots_config = json.loads(roots_path.read_text(encoding="utf-8"))
        assert roots_config["roots"] == [{"path": str(expected_state)}]
        assert roots_config["caches"] == []
        assert "twin_resolution" not in roots_config
        assert "foreign-root" not in roots_path.read_text(encoding="utf-8")
        assert "foreign-cache" not in roots_path.read_text(encoding="utf-8")
        assert "foreign-clones" not in roots_path.read_text(encoding="utf-8")
        assert "BACH_LOCK_SCAN" not in spec["env"]
        snapshot_path = (workspace / "state" / "data" / "catalog" / ".MODULES" / "modules.catalog.json")
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        assert [row["id"] for row in snapshot["modules"]] == ["bach"]
        assert snapshot["modules"][0]["commit_sha"] == "c" * 40
        assert "source_of_truth" not in snapshot["modules"][0]
        assert "private-mirror" not in snapshot_path.read_text(encoding="utf-8")
        assert status_for_workspace(workspace)["runtime"]["health"] == "ok"
        time.sleep(0.1)
        down = down_for_workspace(workspace)
        assert down["stopped"] is True
        assert json.loads((workspace / "ocean.runtime.json").read_text(encoding="utf-8"))["status"] == "stopped"
        modules_catalog.unlink()
        restarted = start_installed_runtime(workspace, health_timeout=10)
        assert restarted["runtime"]["id"] == "bach"
        assert restarted["runtime"]["status"] == "running"
        assert restarted["runtime"]["url"] == f"http://127.0.0.1:{port}"
        assert snapshot_path.is_file()
        restarted_spec = json.loads((workspace / "ocean.runtime-spec.json").read_text(encoding="utf-8"))
        assert restarted_spec["env"]["BACH_OCEAN_INSTALL_WORKSPACE"] == str(workspace.resolve())
        assert restarted_spec["env"]["BACH_HARVEST_LOCK_SCAN"] == str(lock_master / "lock_scan.py")
        assert restarted_spec["env"]["BACH_LOCK_ROOTS_FILE"] == str(roots_path)
        assert json.loads(roots_path.read_text(encoding="utf-8")) == roots_config
        assert "BACH_LOCK_SCAN" not in restarted_spec["env"]
    finally:
        try:
            down_for_workspace(workspace)
        except LifecycleError:
            pass


def test_bach_runtime_lock_roots_are_workspace_only_and_no_replace(tmp_path):
    workspace = tmp_path / "workspace"
    state = workspace / "state"
    runtime = state / "runtime"
    scanner_dir = workspace / "modules" / "lock-master"
    (scanner_dir / "pure-locking").mkdir(parents=True)
    runtime.mkdir(parents=True)
    scanner = scanner_dir / "lock_scan.py"
    scanner.write_text("# fixture\n", encoding="utf-8")
    (scanner_dir / "pure-locking" / "lock_roots.example.json").write_text(json.dumps({
        "default_max_depth": 5,
        "shallow_depth": 2,
        "skip_dirs": [".git", "node_modules"],
        "roots": [{"path": "C:/outside"}],
        "caches": [{"path": "C:/outside/cache.md"}],
        "twin_resolution": {"clone_roots": ["C:/outside/clones"]},
    }), encoding="utf-8")

    config_path = lifecycle._ensure_bach_lock_roots_file(workspace, state, runtime, str(scanner))
    config_bytes = config_path.read_bytes()
    config = json.loads(config_bytes)
    assert config["roots"] == [{"path": str(state.resolve())}]
    assert config["caches"] == []
    assert "twin_resolution" not in config
    assert config["default_max_depth"] == 5
    assert config["shallow_depth"] == 2
    assert config_path.stat().st_nlink == 1
    assert lifecycle._ensure_bach_lock_roots_file(workspace, state, runtime, str(scanner)).read_bytes() == config_bytes

    config_path.write_text("foreign\n", encoding="utf-8")
    with pytest.raises(LifecycleError, match="weicht vom verifizierten Workspace ab"):
        lifecycle._ensure_bach_lock_roots_file(workspace, state, runtime, str(scanner))
    assert config_path.read_text(encoding="utf-8") == "foreign\n"


def test_bach_lock_scanner_binding_requires_exact_fetched_source(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    source = workspace / "modules" / "lock-master"
    for relative in (
        "lock_scan.py", "pure-locking/lock_scan.py", "pure-locking/lock_utils.py",
        "pure-locking/lock_roots.example.json",
    ):
        target = source / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}\n", encoding="utf-8")
    repository = "https://github.com/open201miles/lock-master.git"
    sha = "e" * 40
    proof = {"head": sha, "repository": repository, "workspace_path": str(source),
             "git_root": str(source), "clean": "true"}
    component = {"ref": "module:lock-master", "kind": "module", "status": "resolved",
                 "detail": {"catalog_id": "lock-master", "local_path": str(source),
                            "repository": repository}}
    receipt = {"ref": "module:lock-master", "action": "fetched",
               "detail": {"sha": sha, "verification": proof}}
    monkeypatch.setattr(lifecycle, "verify_fetched_workspace_module", lambda *args: proof)

    assert lifecycle._bach_lock_scanner_path(workspace, [component], None) is None
    assert lifecycle._bach_lock_scanner_path(workspace, [], [receipt]) is None
    assert lifecycle._bach_lock_scanner_path(workspace, [component], [receipt]) == str(source / "lock_scan.py")

    mismatched = json.loads(json.dumps(receipt))
    mismatched["detail"]["verification"]["head"] = "f" * 40
    with pytest.raises(LifecycleError, match="Lock-Master-Paket ist lokal nicht mehr verifizierbar"):
        lifecycle._bach_lock_scanner_path(workspace, [component], [mismatched])


def test_incomplete_plan_does_not_replace_existing_bach_catalog_snapshot(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    modules_catalog = workspace / "modules.json"
    modules_catalog.write_text(json.dumps({"modules": [{
        "id": "bach", "visibility": "public", "commit_sha": "c" * 40,
        "source_of_truth": {"repository": "https://github.com/acme/bach.git"},
    }]}), encoding="utf-8")
    provider, components, _gui_root = _components(workspace)
    transaction = {
        "composition": {"id": "incomplete-bach", "mode": "test", "schema": "fixture"},
        "components": components,
        "fetch": [],
    }
    snapshot_path = workspace / "state" / "data" / "catalog" / ".MODULES" / "modules.catalog.json"
    snapshot_path.parent.mkdir(parents=True)
    snapshot_path.write_text('{"schema":"prior","modules":[]}\n', encoding="utf-8")
    previous_snapshot = snapshot_path.read_bytes()
    port_sock = socket.socket()
    port_sock.bind(("127.0.0.1", 0))
    port = port_sock.getsockname()[1]
    port_sock.close()
    published = []

    monkeypatch.setattr(lifecycle, "run_transaction", lambda **_kwargs: transaction)
    monkeypatch.setattr(lifecycle, "select_runtime_provider", lambda _components: provider)
    monkeypatch.setattr(
        lifecycle,
        "lifecycle_plan",
        lambda _transaction: {"composition": {"id": "incomplete-bach"},
                              "readiness": {"required_components_missing": ["module:missing"]}},
    )
    monkeypatch.setattr(
        lifecycle,
        "write_runtime_projection",
        lambda _workspace, _transaction: (workspace / "manifest.json", workspace / "lock.json"),
    )
    monkeypatch.setattr(lifecycle, "_publish_bach_module_catalog", lambda *_args: published.append(True))

    with pytest.raises(LifecycleError, match="Komposition unvollständig"):
        up_from_paths(
            bundles_root=workspace / "bundles",
            system_manifest=workspace / "system.json",
            modules_catalog=modules_catalog,
            skills_registry=workspace / "skills.json",
            workspace=workspace,
            host="127.0.0.1",
            port=port,
        )
    assert not published
    assert snapshot_path.read_bytes() == previous_snapshot
