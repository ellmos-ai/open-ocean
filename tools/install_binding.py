"""Host and generation binding for local OCEAN install/runtime receipts.

This is local provenance, not a cryptographic signature. Consumers must treat
missing or mismatched binding data as unknown.
"""
from __future__ import annotations

import hashlib
import json
import platform
import re
import uuid
from pathlib import Path
from typing import Any

INSTALL_SCHEMA = "ellmos.open-ocean-install-state.v1"
RUNTIME_SCHEMA = "ellmos.open-ocean-runtime-state.v1"
BINDING_SCHEMA = "ellmos.open-ocean-install-binding.v1"
_HOST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")


def validated_host_id(hostname: str | None = None) -> str | None:
    """Return the measured OS hostname only when it is a safe host identifier."""
    candidate = platform.node() if hostname is None else hostname
    if not isinstance(candidate, str):
        return None
    candidate = candidate.strip()
    # macOS reports "<LocalHostName>.local" unless HostName is set; the mDNS
    # suffix is not part of the stable host label. Real FQDNs stay rejected.
    if candidate.lower().endswith(".local"):
        candidate = candidate[:-len(".local")]
    return candidate if _HOST_ID.fullmatch(candidate) else None


def new_install_binding(hostname: str | None = None) -> dict[str, Any]:
    host_id = validated_host_id(hostname)
    return {
        "schema": BINDING_SCHEMA,
        "generation_id": str(uuid.uuid4()),
        "host_id": host_id,
        "host_id_source": "os_hostname" if host_id else None,
    }


def binding_for_runtime(
    install: dict[str, Any], install_bytes: bytes, workspace: Path, *, hostname: str | None = None,
) -> dict[str, Any] | None:
    """Build a binding for the exact install receipt on the current host."""
    return installation_binding(install, install_bytes, workspace, hostname=hostname)


def installation_binding(
    install: dict[str, Any], install_bytes: bytes, workspace: Path, *, hostname: str | None = None,
) -> dict[str, Any] | None:
    """Validate install evidence independently of runtime liveness or instance ID."""
    binding = install.get("binding")
    if not isinstance(binding, dict) or binding.get("schema") != BINDING_SCHEMA:
        return None
    generation = binding.get("generation_id")
    try:
        if not isinstance(generation, str) or str(uuid.UUID(generation)) != generation:
            return None
    except (ValueError, AttributeError):
        return None
    host_id = binding.get("host_id")
    measured_host = validated_host_id(hostname)
    if (
        install.get("schema") != INSTALL_SCHEMA
        or install.get("workspace") != str(Path(workspace).resolve())
        or not measured_host
        or host_id != measured_host
        or binding.get("host_id_source") != "os_hostname"
    ):
        return None
    return {
        "schema": BINDING_SCHEMA,
        "generation_id": generation,
        "host_id": measured_host,
        "host_id_source": "os_hostname",
        "install_receipt_sha256": hashlib.sha256(install_bytes).hexdigest(),
    }


def runtime_binding_matches(
    install: dict[str, Any], install_bytes: bytes, runtime: dict[str, Any], workspace: Path, *,
    hostname: str | None = None,
) -> bool:
    """Validate same-workspace, same-generation, same-host receipt linkage."""
    expected = binding_for_runtime(install, install_bytes, workspace, hostname=hostname)
    if expected is None or runtime.get("schema") != RUNTIME_SCHEMA:
        return False
    if not install_binding_matches(install, install_bytes, runtime.get("install_binding"), workspace,
                                  hostname=hostname):
        return False
    instance_id = runtime.get("instance_id")
    try:
        return isinstance(instance_id, str) and str(uuid.UUID(instance_id)) == instance_id
    except (ValueError, AttributeError):
        return False


def install_binding_matches(
    install: dict[str, Any], install_bytes: bytes, observed: Any, workspace: Path, *,
    hostname: str | None = None,
) -> bool:
    """Compare a runtime/spec binding with the exact current install receipt."""
    expected = binding_for_runtime(install, install_bytes, workspace, hostname=hostname)
    return expected is not None and observed == expected


def binding_for_supervisor(spec: dict[str, Any], workspace: Path) -> dict[str, Any] | None:
    """Return the spec binding only when it matches the local install receipt."""
    observed = spec.get("install_binding")
    if not isinstance(observed, dict):
        return None
    try:
        raw = (Path(workspace) / "ocean.install.json").read_bytes()
        install = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(install, dict) or not install_binding_matches(install, raw, observed, workspace):
        return None
    return dict(observed)
