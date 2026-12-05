from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest

from tools import ocean_lifecycle as lifecycle
from tools.install_binding import (
    INSTALL_SCHEMA,
    RUNTIME_SCHEMA,
    binding_for_runtime,
    binding_for_supervisor,
    new_install_binding,
    runtime_binding_matches,
    validated_host_id,
)
from tools import install_binding as binding_module
from tools.ocean_lifecycle import RuntimeProvider


HOST = "FIXTURE-HOST"


def _install(workspace: Path, *, hostname: str = HOST) -> tuple[dict, bytes]:
    value = {
        "schema": INSTALL_SCHEMA,
        "recorded_at": "2026-12-04T10:00:00Z",
        "workspace": str(workspace.resolve()),
        "binding": new_install_binding(hostname),
        "plan": {"transaction": {"components": []}},
    }
    raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
    return value, raw


def _runtime(install: dict, raw: bytes, workspace: Path, *, hostname: str = HOST) -> dict:
    return {
        "schema": RUNTIME_SCHEMA,
        "instance_id": str(uuid.uuid4()),
        "status": "running",
        "install_binding": binding_for_runtime(install, raw, workspace, hostname=hostname),
    }


def test_current_receipt_binding_matches_exact_generation_workspace_host_and_bytes(tmp_path):
    install, raw = _install(tmp_path)
    runtime = _runtime(install, raw, tmp_path)

    assert runtime_binding_matches(install, raw, runtime, tmp_path, hostname=HOST)
    assert not runtime_binding_matches(install, raw + b" ", runtime, tmp_path, hostname=HOST)


def test_supervisor_emits_only_a_matching_receipt_binding(tmp_path, monkeypatch):
    monkeypatch.setattr(binding_module.platform, "node", lambda: HOST)
    install, raw = _install(tmp_path)
    (tmp_path / "ocean.install.json").write_bytes(raw)
    binding = binding_for_runtime(install, raw, tmp_path, hostname=HOST)
    assert binding_for_supervisor({"install_binding": binding}, tmp_path) == binding
    (tmp_path / "ocean.install.json").write_bytes(raw + b" ")
    assert binding_for_supervisor({"install_binding": binding}, tmp_path) is None
    (tmp_path / "ocean.install.json").unlink()
    assert binding_for_supervisor({"install_binding": binding}, tmp_path) is None


@pytest.mark.parametrize("case", ["missing", "wrong-host", "wrong-generation", "wrong-workspace", "bad-instance"])
def test_missing_or_mismatched_runtime_binding_stays_unknown(tmp_path, case):
    install, raw = _install(tmp_path)
    runtime = _runtime(install, raw, tmp_path)
    if case == "missing":
        runtime.pop("install_binding")
    elif case == "wrong-host":
        runtime["install_binding"]["host_id"] = "OTHER-HOST"
    elif case == "wrong-generation":
        runtime["install_binding"]["generation_id"] = str(uuid.uuid4())
    elif case == "wrong-workspace":
        install["workspace"] = str(tmp_path / "other")
    else:
        runtime["instance_id"] = "not-a-uuid"

    assert not runtime_binding_matches(install, raw, runtime, tmp_path, hostname=HOST)


def test_macos_mdns_suffix_is_not_part_of_host_id():
    assert validated_host_id("Lukass-Mac-Studio.local") == "Lukass-Mac-Studio"
    assert validated_host_id("Mac-1764940123456.LOCAL") == "Mac-1764940123456"


@pytest.mark.parametrize("hostname", ["", "bad host", "host.example.org", "../host", ".local", "a.b.local"])
def test_invalid_or_unavailable_os_host_id_remains_open(hostname, monkeypatch):
    assert validated_host_id(hostname) is None
    binding = new_install_binding(hostname)
    assert binding["host_id"] is None
    assert binding["host_id_source"] is None
    monkeypatch.setattr(binding_module.platform, "node", lambda: "")
    assert validated_host_id() is None


def test_up_writer_persists_binding_and_passes_exact_receipt_hash_to_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(lifecycle, "new_install_binding", lambda: new_install_binding(HOST))
    monkeypatch.setattr(
        lifecycle,
        "binding_for_runtime",
        lambda value, raw, workspace: binding_for_runtime(value, raw, workspace, hostname=HOST),
    )
    transaction = {"components": []}
    plan = {"composition": {"id": "fixture"}, "readiness": {"required_components_missing": []}}
    monkeypatch.setattr(lifecycle, "run_transaction", lambda **kwargs: transaction)
    monkeypatch.setattr(lifecycle, "lifecycle_plan", lambda value: plan)
    provider = RuntimeProvider("fixture", "module:fixture", tmp_path, {}, None, {})
    monkeypatch.setattr(lifecycle, "select_runtime_provider", lambda components: provider)
    monkeypatch.setattr(
        lifecycle, "write_runtime_projection", lambda workspace, value: (tmp_path / "manifest", tmp_path / "lock")
    )
    monkeypatch.setattr(lifecycle, "_assert_composition_complete", lambda value, workspace: None)
    observed = {}

    def fake_start(*args, **kwargs):
        observed.update(kwargs)
        return {"status": "running", "instance_id": "fixture-runtime", "runtime_url": "http://127.0.0.1:8800"}

    monkeypatch.setattr(lifecycle, "start_runtime", fake_start)
    workspace = tmp_path / "ws"
    modules_catalog = tmp_path / "modules.json"
    modules_catalog.write_text('{"modules": []}', encoding="utf-8")
    result = lifecycle.up_from_paths(
        bundles_root=tmp_path,
        system_manifest=tmp_path / "system.json",
        modules_catalog=modules_catalog,
        skills_registry=tmp_path / "skills.json",
        workspace=workspace,
        host="127.0.0.1",
        port=8800,
    )

    assert result["runtime"]["instance_id"] == "fixture-runtime"
    receipt_bytes = (workspace / "ocean.install.json").read_bytes()
    install = json.loads(receipt_bytes)
    assert install["binding"]["host_id"] == HOST
    assert install["binding"]["host_id_source"] == "os_hostname"
    assert uuid.UUID(install["binding"]["generation_id"])
    assert observed["install_binding"]["install_receipt_sha256"]
    assert observed["install_binding"] == binding_for_runtime(install, receipt_bytes, workspace, hostname=HOST)


def test_installed_start_reuses_binding_but_does_not_rebind_old_or_foreign_receipts(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    install, raw = _install(workspace)
    (workspace / "ocean.install.json").write_bytes(raw)
    (workspace / "ocean.runtime-spec.json").write_text(
        json.dumps({"env": {"ELLMOS_CORE_HOST": "127.0.0.1", "ELLMOS_CORE_PORT": 8800}}), encoding="utf-8"
    )
    (workspace / "sovereign.manifest.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(lifecycle, "binding_for_runtime", lambda value, data, path: binding_for_runtime(
        value, data, path, hostname=HOST
    ))
    monkeypatch.setattr(lifecycle, "status_for_workspace", lambda path: {"runtime": {"control": "stopped", "health": "unknown"}})
    provider = RuntimeProvider("fixture", "module:fixture", tmp_path, {}, None, {})
    monkeypatch.setattr(lifecycle, "select_runtime_provider", lambda components: provider)
    observed = {}

    def fake_start(*args, **kwargs):
        observed.update(kwargs)
        return {"status": "running", "instance_id": "fixture-runtime", "runtime_url": "http://127.0.0.1:8800"}

    monkeypatch.setattr(lifecycle, "start_runtime", fake_start)
    lifecycle.start_installed_runtime(workspace)
    assert observed["install_binding"] == binding_for_runtime(install, raw, workspace, hostname=HOST)

    install.pop("binding")
    old_raw = json.dumps(install).encode("utf-8")
    (workspace / "ocean.install.json").write_bytes(old_raw)
    lifecycle.start_installed_runtime(workspace)
    assert observed["install_binding"] is None


def test_initial_launch_failure_can_resume_the_same_bound_install(tmp_path, monkeypatch):
    monkeypatch.setattr(binding_module.platform, "node", lambda: HOST)
    monkeypatch.setattr(lifecycle, "_assert_runtime_start_available", lambda *args, **kwargs: None)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    modules_catalog = tmp_path / "modules.json"
    modules_catalog.write_text('{"modules": []}', encoding="utf-8")
    manifest = workspace / "sovereign.manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    transaction = {"components": []}
    monkeypatch.setattr(lifecycle, "run_transaction", lambda **kwargs: transaction)
    monkeypatch.setattr(lifecycle, "lifecycle_plan", lambda result: {
        "composition": {"id": "fixture"},
        "readiness": {"full_composition": True, "required_components_missing": []},
        "transaction": result,
    })
    provider = RuntimeProvider("bach", "module:bach", tmp_path, {}, None, {})
    monkeypatch.setattr(lifecycle, "select_runtime_provider", lambda components: provider)
    monkeypatch.setattr(lifecycle, "write_runtime_projection", lambda *args: (manifest, tmp_path / "lock"))
    attempts = []

    def fake_start(*args, host, port, install_binding, **kwargs):
        attempts.append((host, port, install_binding))
        if len(attempts) == 1:
            raise lifecycle.LifecycleError("simulated bootstrap failure")
        return {"status": "running", "instance_id": "fixture-runtime", "runtime_url": f"http://{host}:{port}"}

    monkeypatch.setattr(lifecycle, "start_runtime", fake_start)
    with pytest.raises(lifecycle.LifecycleError, match="simulated bootstrap failure"):
        lifecycle.up_from_paths(
            bundles_root=tmp_path,
            system_manifest=tmp_path / "system.json",
            modules_catalog=modules_catalog,
            skills_registry=tmp_path / "skills.json",
            workspace=workspace,
            host="127.0.0.1",
            port=8812,
        )

    receipt = workspace / lifecycle.INSTALL_STATE
    original = receipt.read_bytes()
    assert (workspace / "state/data/catalog/.MODULES/modules.catalog.json").is_file()
    assert not (workspace / lifecycle.RUNTIME_SPEC).exists()
    assert lifecycle.status_for_workspace(workspace)["runtime"]["control"] == "stopped"
    started = lifecycle.start_installed_runtime(workspace)
    assert started["runtime"]["url"] == "http://127.0.0.1:8812"
    assert attempts[0] == attempts[1]
    assert receipt.read_bytes() == original

    foreign = json.loads(original)
    foreign["binding"]["host_id"] = "OTHER-HOST"
    receipt.write_text(json.dumps(foreign), encoding="utf-8")
    with pytest.raises(lifecycle.LifecycleError, match="ocean.runtime-spec.json"):
        lifecycle.start_installed_runtime(workspace)
    assert len(attempts) == 2
