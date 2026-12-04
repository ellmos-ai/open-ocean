"""Local BACH runtime adapter contract and loopback lifecycle smoke."""

from __future__ import annotations

import json
import socket
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import tools.ocean_lifecycle as lifecycle
from tools.ocean_lifecycle import (
    LifecycleError,
    RuntimeProvider,
    _bach_runtime_spec,
    down_for_workspace,
    lifecycle_plan,
    start_installed_runtime,
    status_for_workspace,
    up_from_paths,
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
a=p.parse_args(); ThreadingHTTPServer((a.host,a.port), Handler).serve_forever()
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


def test_bach_adapter_requires_declared_server_and_verified_shared_gui(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    provider, components, gui_root = _components(workspace)
    calls = []

    def verify(path, commit, digest):
        calls.append((path, commit, digest))
        return SimpleNamespace(installed_verified=True)

    monkeypatch.setattr(lifecycle, "verify_installed_gui", verify)
    monkeypatch.setattr(lifecycle, "_validate_bach_dependencies", lambda *_: None)
    spec = _bach_runtime_spec(provider, components, workspace, workspace / "manifest.json", "127.0.0.1", 8123)

    assert calls == [(gui_root, "a" * 40, "b" * 64)]
    assert spec["runtime_id"] == "bach"
    assert spec["command"] == [sys.executable, "-m", "gui.server", "--host", "127.0.0.1", "--port", "8123"]
    assert spec["cwd"] == str(workspace.resolve())
    assert spec["bind"] == {"host": "127.0.0.1", "port": 8123}
    assert spec["health_url"] == "http://127.0.0.1:8123/api/health"
    for key in (
        "BACH_DB", "BACH_LOCAL_DIR", "BACH_BACKUPS_DIR", "BACH_SLOTS_CONFIG_PATH",
        "BACH_CATALOG_AI_ROOT", "BACH_CATALOG_SKILLS_REGISTRY", "BACH_CATALOG_GITHUBBOT_CONFIG",
        "BACH_CATALOG_SYNC_ROOT", "BACH_DATA_DIR", "BACH_RUNTIME_DIR", "ELLMOS_MODULES_ROOT",
        "ELLMOS_SKILLS_REPO", "REPOS_ROOT", "HOME", "USERPROFILE", "OneDrive",
    ):
        assert Path(spec["env"][key]).resolve().is_relative_to((workspace / "state").resolve())
    assert Path(spec["env"]["ELLMOS_SYSTEM_GUI_DIST"]).resolve().is_relative_to(workspace.resolve())
    assert spec["env"]["BACH_IDLE_WORKER"] == "0"
    assert spec["env"]["BACH_ALLOW_ONEDRIVE_DB_FALLBACK"] == "0"
    assert spec["env"]["BACH_CONTROL_HOST"] == "127.0.0.1"
    assert spec["env"]["BACH_CONTROL_PORT"] == "0"
    assert spec["inherit_env"] is False
    assert spec["env"]["ELLMOS_SYSTEM_GUI_DIST"] == str((gui_root / "dist").resolve())
    assert str(Path.home() / "OneDrive").casefold() not in json.dumps(spec).casefold()
    plan = lifecycle_plan({"components": components, "composition": {"id": "fixture-bach"}})
    assert plan["runtime"]["id"] == "bach"
    assert plan["readiness"]["runtime_host"] is True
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


def test_bach_runtime_runs_and_stops_through_workspace_control(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _provider, components, _gui_root = _components(workspace)
    monkeypatch.setattr(lifecycle, "verify_installed_gui", lambda *_: SimpleNamespace(installed_verified=True))
    monkeypatch.setattr(lifecycle, "_validate_bach_dependencies", lambda *_: None)
    port_sock = socket.socket()
    port_sock.bind(("127.0.0.1", 0))
    port = port_sock.getsockname()[1]
    port_sock.close()

    transaction = {
        "composition": {"id": "fixture-bach", "mode": "test", "schema": "fixture"},
        "components": components,
        "fetch": [],
    }
    monkeypatch.setattr(lifecycle, "run_transaction", lambda **_kwargs: transaction)
    up = up_from_paths(
        bundles_root=workspace / "bundles",
        system_manifest=workspace / "system.json",
        modules_catalog=workspace / "modules.json",
        skills_registry=workspace / "skills.json",
        workspace=workspace,
        host="127.0.0.1",
        port=port,
        health_timeout=10,
    )
    try:
        spec = json.loads((workspace / "ocean.runtime-spec.json").read_text(encoding="utf-8"))
        assert up["runtime"]["id"] == "bach"
        assert up["runtime"]["status"] == "running"
        assert spec["bind"] == {"host": "127.0.0.1", "port": port}
        assert Path(spec["env"]["BACH_DB"]).is_relative_to(workspace / "state")
        assert status_for_workspace(workspace)["runtime"]["health"] == "ok"
        time.sleep(0.1)
        down = down_for_workspace(workspace)
        assert down["stopped"] is True
        assert json.loads((workspace / "ocean.runtime.json").read_text(encoding="utf-8"))["status"] == "stopped"
        restarted = start_installed_runtime(workspace, health_timeout=10)
        assert restarted["runtime"]["id"] == "bach"
        assert restarted["runtime"]["status"] == "running"
        assert restarted["runtime"]["url"] == f"http://127.0.0.1:{port}"
    finally:
        try:
            down_for_workspace(workspace)
        except LifecycleError:
            pass
