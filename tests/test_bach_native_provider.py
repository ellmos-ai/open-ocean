"""Bounded contract tests for the explicitly injected BACH ASGI adapter."""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from tools.bach_native_provider import BachNativeProvider
from tools.gui_bridge import GuiBridge, mount_gui_bridge


def _bach_test_app():
    app = FastAPI()

    @app.middleware("http")
    async def device_auth(request, call_next):
        if request.headers.get("authorization") != "Bearer native-device":
            return JSONResponse({"detail": "device token required"}, status_code=401)
        return await call_next(request)

    @app.get("/api/system/workers")
    async def workers():
        return {"schema": "bach.workers.status.v1", "availability": "available", "workers": []}

    @app.get("/api/system/core-agents")
    async def slots():
        return {"agents": [{"id": "fixture-slot"}], "runtime_verified": False}

    @app.get("/api/system/core-agents/timeline")
    async def timeline():
        return {"schema": "bach.agent-timeline.v1", "events": []}

    @app.post("/api/system/core-agents/{slot_id}/toggle")
    async def toggle(slot_id: str, request: Request):
        return {"technical_agent_id": slot_id, "ack": await request.json()}

    @app.get("/api/tasks")
    async def tasks(status: str = "nonterminal", limit: int = 100):
        return {"tasks": [], "status": status, "limit": limit}

    @app.get("/api/tasks/{task_id}")
    async def task_detail(task_id: int):
        return {"id": task_id, "task_version": "fixture-version"}

    @app.post("/api/tasks/{task_id}/lease")
    async def acquire(task_id: int, request: Request):
        payload = await request.json()
        return {"task_id": task_id, "lease_status": "active", "worker_id": payload["worker_id"]}

    return app


def _ocean_client(provider=None):
    app = FastAPI()
    bridge = GuiBridge(native_agents=provider)
    mount_gui_bridge(app, bridge, lambda _request: None, lambda _request: None)
    return TestClient(app)


def test_native_provider_unset_fails_closed():
    response = _ocean_client().get("/api/agents/native/slots")
    assert response.status_code == 503
    assert response.json()["reason"] == "native_provider_not_configured"


def test_ocean_session_does_not_replace_bach_device_auth():
    client = _ocean_client(BachNativeProvider(_bach_test_app()))
    denied = client.get("/api/agents/native/slots", headers={"Authorization": "Bearer ocean-session-only"})
    assert denied.status_code == 401
    allowed = client.get("/api/agents/native/slots", headers={"X-BACH-Device-Token": "native-device"})
    assert allowed.status_code == 200
    assert allowed.json()["agents"][0]["id"] == "fixture-slot"


def test_only_fixed_task_lease_action_is_exposed():
    client = _ocean_client(BachNativeProvider(_bach_test_app()))
    headers = {"X-BACH-Device-Token": "native-device"}
    rejected = client.post("/api/agents/native/tasks", headers=headers,
                           json={"action": "start_worker", "slot_id": "fixture-slot"})
    assert rejected.status_code == 422
    accepted = client.post("/api/agents/native/tasks", headers=headers, json={
        "action": "acquire_lease", "task_id": 9, "worker_id": "fixture-worker",
        "host": "fixture-host", "request_id": "fixture-request", "task_version": "v1",
    })
    assert accepted.status_code == 200
    assert accepted.json() == {"task_id": 9, "lease_status": "active", "worker_id": "fixture-worker"}


def test_common_gui_routes_bind_to_injected_provider():
    client = _ocean_client(BachNativeProvider(_bach_test_app()))
    headers = {"X-BACH-Device-Token": "native-device"}
    assert client.get("/api/system/workers").status_code == 401
    workers = client.get("/api/system/workers", headers=headers)
    assert workers.status_code == 200 and workers.json()["schema"] == "bach.workers.status.v1"
    assert client.get("/api/system/core-agents", headers=headers).status_code == 200
    assert client.get("/api/system/core-agents/timeline", headers=headers).json()["schema"] == "bach.agent-timeline.v1"
    task_list = client.get("/api/tasks?limit=1", headers=headers)
    assert task_list.status_code == 200 and task_list.json()["limit"] == 1
    assert client.get("/api/tasks/9", headers=headers).json()["task_version"] == "fixture-version"
    lease = client.post("/api/tasks/9/lease", headers=headers, json={
        "worker_id": "fixture-worker", "host": "fixture-host", "request_id": "fixture-request",
        "task_version": "fixture-version",
    })
    assert lease.status_code == 200 and lease.json()["lease_status"] == "active"
    rejected = client.post("/api/system/core-agents/fixture-slot/toggle", headers=headers,
                           json={"enabled": True, "configuration_version": "stale"})
    assert rejected.status_code == 422
    toggle = client.post("/api/system/core-agents/fixture-slot/toggle", headers=headers, json={
        "enabled": False, "configuration_version": "a" * 64,
    })
    assert toggle.status_code == 200 and toggle.json()["technical_agent_id"] == "fixture-slot"
