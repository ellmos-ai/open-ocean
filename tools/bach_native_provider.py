"""Narrow ASGI adapter for BACH's native, device-authenticated task API.

The host must inject BACH's actual ASGI application. No URL, route, credential,
database or provider choice can be supplied by an HTTP request.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

import httpx

try:
    from .gui_bridge import BridgeUnavailable
except ImportError:  # pragma: no cover - direct script or bundled import
    from tools.gui_bridge import BridgeUnavailable


@dataclass(frozen=True)
class NativeResponse:
    status_code: int
    body: Any


class BachNativeProvider:
    """Use only BACH's real ASGI app and fixed native routes."""

    def __init__(self, app: Any):
        if app is None or not callable(app):
            raise ValueError("a BACH ASGI application is required")
        self._app = app

    @staticmethod
    def _auth_headers(request) -> dict[str, str]:
        headers: dict[str, str] = {}
        # A provider-session bearer is never forwarded or reinterpreted as a
        # BACH device credential. Callers must present an explicitly named BACH
        # token or BACH's device cookie; the native middleware validates it.
        device_token = request.headers.get("x-bach-device-token", "")
        if re.fullmatch(r"[A-Za-z0-9._~-]{1,8192}", device_token):
            headers["authorization"] = "Bearer " + device_token
        device_cookie = request.cookies.get("bach_device_token", "")
        if re.fullmatch(r"[A-Za-z0-9._~-]{1,8192}", device_cookie):
            headers["cookie"] = "bach_device_token=" + device_cookie
        return headers

    async def _request(self, request, method: str, path: str, *, params=None, payload=None) -> NativeResponse:
        try:
            transport = httpx.ASGITransport(app=self._app)
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost",
                                         timeout=8.0, trust_env=False) as client:
                response = await client.request(method, path, headers=self._auth_headers(request),
                                                params=params, json=payload)
            try:
                body = response.json()
            except ValueError:
                raise BridgeUnavailable("BACH native API returned a non-JSON response") from None
            if not isinstance(body, (dict, list)):
                raise BridgeUnavailable("BACH native API returned an invalid response")
            return NativeResponse(response.status_code, body)
        except BridgeUnavailable:
            raise
        except Exception as exc:
            raise BridgeUnavailable("BACH native ASGI provider is unavailable") from exc

    async def slots(self, request) -> NativeResponse:
        return await self._request(request, "GET", "/api/system/core-agents")

    async def workers(self, request) -> NativeResponse:
        return await self._request(request, "GET", "/api/system/workers")

    async def timeline(self, request) -> NativeResponse:
        return await self._request(request, "GET", "/api/system/core-agents/timeline")

    async def toggle_slot(self, request, slot_id: str, payload: Any) -> NativeResponse:
        if not isinstance(slot_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", slot_id):
            return NativeResponse(422, {"detail": "invalid_slot_id"})
        if (not isinstance(payload, dict) or set(payload) != {"enabled", "configuration_version"}
                or type(payload.get("enabled")) is not bool
                or not isinstance(payload.get("configuration_version"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", payload["configuration_version"])):
            return NativeResponse(422, {"detail": "invalid_slot_toggle"})
        return await self._request(request, "POST", f"/api/system/core-agents/{slot_id}/toggle",
                                   payload=payload)

    async def tasks(self, request, query: dict[str, str]) -> NativeResponse:
        allowed = {key: value for key, value in query.items() if key in {
            "status", "assignment_group", "priority", "q", "assigned_to", "limit", "offset"
        }}
        return await self._request(request, "GET", "/api/tasks", params=allowed)

    async def task_detail(self, request, task_id: int) -> NativeResponse:
        if type(task_id) is not int or task_id < 1:
            return NativeResponse(422, {"detail": "invalid_task_id"})
        return await self._request(request, "GET", f"/api/tasks/{task_id}")

    async def acquire_task_lease(self, request, payload: Any, *, task_id: int | None = None) -> NativeResponse:
        """One typed existing BACH action: acquire a task lease, never start work."""
        if not isinstance(payload, dict):
            return NativeResponse(422, {"detail": "invalid_lease_request"})
        alias_action = task_id is None
        if alias_action:
            if payload.get("action") != "acquire_lease":
                return NativeResponse(422, {"detail": "unsupported_native_action"})
            task_id = payload.get("task_id")
        elif "action" in payload:
            return NativeResponse(422, {"detail": "invalid_lease_request"})
        if type(task_id) is not int or task_id < 1:
            return NativeResponse(422, {"detail": "invalid_task_id"})
        fields = ("worker_id", "host", "request_id", "task_version")
        allowed = set(fields) | {"result_generation", "intent", "ttl_profile"}
        if alias_action:
            allowed |= {"action", "task_id"}
        if set(payload) - allowed:
            return NativeResponse(422, {"detail": "invalid_lease_request"})
        if any(not isinstance(payload.get(key), str) or not payload[key] or len(payload[key]) > 256
               for key in fields):
            return NativeResponse(422, {"detail": "invalid_lease_request"})
        optional = ("result_generation", "intent", "ttl_profile")
        if any(key in payload and (not isinstance(payload[key], str) or len(payload[key]) > 512)
               for key in optional):
            return NativeResponse(422, {"detail": "invalid_lease_request"})
        body = {key: payload[key] for key in fields + optional if key in payload}
        return await self._request(request, "POST", f"/api/tasks/{task_id}/lease", payload=body)
