"""Identity, Authority & Escalation Ladder, Persona-Routing v2, Learning-Loop & Agent-Library contracts.

Covers:
  * #1958: Canonical authority & escalation ladder (worker -> reviewer -> boss -> operator -> user_gate)
  * #2447, #2448, #2452: persona-routing manifest v2 validation (`roles[]` and `maintenance[]`)
  * #1999-#2003: learning-loop candidate contract (Skill-Gaertner-Pipeline, formerly Hermes)
  * #2478: agent-library 3-tab catalog projection (templates, prompt_agents, chains)
"""
from __future__ import annotations

import hashlib
import importlib
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

ESCALATION_SCHEMA = "ellmos.escalation-ladder.v1"
AUTHORITY_EVIDENCE_SCHEMA = "ellmos.authority-evidence.v1"
COGNITIVE_AUTHORITY_LOOP_SCHEMA = "ellmos.cognitive-authority-loop.v1"
THREE_PILLAR_ADMISSION_SCHEMA = "ellmos.three-pillar-admission.v1"
PERSONA_ROUTING_SCHEMA = "ellmos.persona-routing.v2"
LEARNING_CANDIDATE_SCHEMA = "ellmos.learning-loop-candidate.v1"
AGENT_LIBRARY_SCHEMA = "ellmos.agent-library.v1"
ROLE_SOCKET_CATALOG_SCHEMA = "ellmos.role-socket-catalog.v1"

# Flexible provider sockets decouple Ocean/BACH roles from a fixed LLM vendor (`clutch` + `agents-heart`).
PROVIDER_SOCKET_PROFILES: dict[str, dict[str, Any]] = {
    "reasoning_coordinator": {
        "socket_id": "reasoning_coordinator",
        "description": "High-reasoning coordinator socket for Umbrella/Boss routing and multi-step orchestration.",
        "providers": {
            "claude": "claude-opus-4-6",
            "codex": "gpt-5.4",
            "agy": "gemini-3.1-pro",
            "kimi": "kimi-k2.5",
            "ollama": "qwen3.5:35b-a3b",
            "openrouter": "anthropic/claude-opus-4-6",
        },
    },
    "domain_specialist": {
        "socket_id": "domain_specialist",
        "description": "Balanced specialist socket for domain experts, audits, and structured report generation.",
        "providers": {
            "claude": "claude-sonnet-4-6",
            "codex": "gpt-5.4-mini",
            "agy": "gemini-3-flash",
            "kimi": "kimi-k2.5",
            "ollama": "qwen3.5:35b-a3b",
            "openrouter": "anthropic/claude-sonnet-4-6",
        },
    },
    "fast_worker": {
        "socket_id": "fast_worker",
        "description": "Low-latency execution socket for atomic worker tasks, ticket triage, and hygiene scans.",
        "providers": {
            "claude": "claude-haiku-4-5",
            "codex": "gpt-5.4-mini",
            "agy": "gemini-3-flash-lite",
            "kimi": "kimi-k2.5",
            "ollama": "qwen2.5-coder:14b",
            "openrouter": "google/gemini-2.5-flash",
        },
    },
}

# Canonical BACH Boss (Coordinator) & Expert roles mapped to Ocean dual-routing + flexible provider sockets.
OCEAN_ROLE_ROUTING_AND_SOCKET_CATALOG: tuple[dict[str, Any], ...] = (
    # --- 6 Coordinators (formerly BACH Boss Agents) ---
    {
        "id": "ati",
        "label": "ATI (Software-Entwicklung & Tooling)",
        "tier": "coordinator",
        "legacy_bach_kind": "boss",
        "semantic_route": "projekt-pipeline-umbrella",
        "deterministic_route": "controlcenter_resolve_semantic_route(domain='dev')",
        "socket_id": "reasoning_coordinator",
        "experts": ("entwickler-agent", "system-architekt", "devops-experte"),
    },
    {
        "id": "bueroassistent",
        "label": "Büroassistent (Steuern, Verwaltung & Dokumente)",
        "tier": "coordinator",
        "legacy_bach_kind": "boss",
        "semantic_route": "office-administration-umbrella",
        "deterministic_route": "controlcenter_resolve_semantic_route(domain='office')",
        "socket_id": "reasoning_coordinator",
        "experts": ("steuer-agent", "foerderplaner", "bewerbungsexperte", "rechtsberater"),
    },
    {
        "id": "finanz-assistent",
        "label": "Finanz-Assistent (Banking, Budget & Versicherungen)",
        "tier": "coordinator",
        "legacy_bach_kind": "boss",
        "semantic_route": "finance-insurance-umbrella",
        "deterministic_route": "controlcenter_resolve_semantic_route(domain='finance')",
        "socket_id": "reasoning_coordinator",
        "experts": ("finanz-experte", "versicherungs-experte", "immobilien-experte"),
    },
    {
        "id": "gesundheitsassistent",
        "label": "Gesundheitsassistent (Medizin, Labor & Prävention)",
        "tier": "coordinator",
        "legacy_bach_kind": "boss",
        "semantic_route": "therapie-umbrella",
        "deterministic_route": "controlcenter_resolve_semantic_route(domain='health_therapy')",
        "socket_id": "reasoning_coordinator",
        "experts": ("gesundheitsverwalter", "psychologischer-berater"),
    },
    {
        "id": "persoenlicher-assistent",
        "label": "Persönlicher Assistent (Alltag, Termine & Kontakte)",
        "tier": "coordinator",
        "legacy_bach_kind": "boss",
        "semantic_route": "personal-life-umbrella",
        "deterministic_route": "controlcenter_resolve_semantic_route(domain='personal')",
        "socket_id": "reasoning_coordinator",
        "experts": ("reise-experte", "haushalts-experte", "kommunikations-experte"),
    },
    {
        "id": "produktivitaet",
        "label": "Produktivität (Selbstmanagement & Ziele)",
        "tier": "coordinator",
        "legacy_bach_kind": "boss",
        "semantic_route": "selbstmanagement",
        "deterministic_route": "controlcenter_resolve_semantic_route(domain='productivity')",
        "socket_id": "reasoning_coordinator",
        "experts": ("projekt-experte", "qualitaets-experte", "dokumentations-experte", "forschungs-experte"),
    },
    # --- Representative Domain Experts (with flexible provider sockets) ---
    {
        "id": "steuer-agent",
        "label": "Steuer-Experte (Belege & ELSTER)",
        "tier": "expert",
        "legacy_bach_kind": "expert",
        "semantic_route": "office-administration-umbrella -> steuer-agent",
        "deterministic_route": "controlcenter_switch_profile(profile='office-tax')",
        "socket_id": "domain_specialist",
    },
    {
        "id": "foerderplaner",
        "label": "Förderplaner (ICF & Teilhabeplanung)",
        "tier": "expert",
        "legacy_bach_kind": "expert",
        "semantic_route": "therapie-umbrella -> foerderplaner",
        "deterministic_route": "controlcenter_switch_profile(profile='therapy-icf')",
        "socket_id": "domain_specialist",
    },
    {
        "id": "bewerbungsexperte",
        "label": "Bewerbungsexperte (CV, Matching & Anschreiben)",
        "tier": "expert",
        "legacy_bach_kind": "expert",
        "semantic_route": "office-administration-umbrella -> bewerbungsexperte",
        "deterministic_route": "controlcenter_find_skill(query='bewerbungsexperte')",
        "socket_id": "domain_specialist",
    },
    {
        "id": "gesundheitsverwalter",
        "label": "Gesundheitsverwalter (Befunde & Medikation)",
        "tier": "expert",
        "legacy_bach_kind": "expert",
        "semantic_route": "therapie-umbrella -> gesundheitsverwalter",
        "deterministic_route": "controlcenter_switch_profile(profile='health-records')",
        "socket_id": "domain_specialist",
    },
    {
        "id": "psychologischer-berater",
        "label": "Psychologischer Berater (Stabilisierung & Gesprächsführung)",
        "tier": "expert",
        "legacy_bach_kind": "expert",
        "semantic_route": "therapie-umbrella -> counseling-basics",
        "deterministic_route": "controlcenter_find_skill(query='therapie-umbrella')",
        "socket_id": "domain_specialist",
    },
    {
        "id": "forschungs-experte",
        "label": "Forschungs-Experte (Literatur, ArXiv & Claim-Mode)",
        "tier": "expert",
        "legacy_bach_kind": "expert",
        "semantic_route": "research-umbrella -> claim-mode",
        "deterministic_route": "controlcenter_find_skill(query='claim-mode')",
        "socket_id": "domain_specialist",
    },
    {
        "id": "dokumentations-experte",
        "label": "Dokumentations-Experte (Doc-Keeper & 3-Ursachen-Prüfung)",
        "tier": "expert",
        "legacy_bach_kind": "expert",
        "semantic_route": "docs-analysis -> doc-keeper",
        "deterministic_route": "controlcenter_find_skill(query='docs-analysis')",
        "socket_id": "domain_specialist",
    },
)

AUTHORITY_TUNNEL_TIERS = (
    "semantic_tunneling",     # Tier 1: Dynamic everyday reversible work (authority_ref / goal context)
    "quote_evidence_tunnel",  # Tier 2: Deterministic verbatim quote check against source (NemoFold evidence.py)
    "hard_gate",              # Tier 3: Cryptographic / LOCK.user / hashed security question gate
)
INWARD_FIRST_AUTHORITY_CASCADE = (
    "context_tunnel_and_goal",
    "decisions_and_user_mind",
    "parent_orchestrator",
    "user_gate",
)

AUTHORITY_LEVELS = ("worker", "reviewer", "boss", "operator", "user_gate")
ACTION_MIN_AUTHORITY = {
    "task_execute": "worker",
    "branch_commit": "worker",
    "internal_delivery": "worker",
    "task_review": "reviewer",
    "result_accept": "reviewer",
    "role_dispatch": "boss",
    "maintenance_schedule": "boss",
    "protected_branch_merge": "operator",
    "module_activate": "operator",
    "public_branch_push": "operator",
    "external_publish": "user_gate",
    "store_submission": "user_gate",
    "lock_override": "user_gate",
    "public_tag_push": "user_gate",
    "wip_remote_push": "user_gate",
    "data_file_stage": "user_gate",
    "destructive_delete": "user_gate",
}
# Precedence for competing verified authority sources (highest -> lowest).
AUTHORITY_SOURCE_HIERARCHY = (
    "live_user_word",
    "recent_user_session",
    "prior_user_word",
    "explicit_user_decision",
    "decision_ledger",
    "decision_avatar",
    "stored_policy_rule",
    "user_mind_hypothesis",
    "model_inference",
)
# 5 concentric proximity radii aligned with /disambiguator Phase 2 & agent-trust-gate.
AUTHORITY_PROXIMITY_RADII: dict[str, tuple[int, float]] = {
    "live_user_word": (1, 1.00),
    "recent_user_session": (2, 0.85),
    "prior_user_word": (2, 0.85),
    "explicit_user_decision": (3, 0.70),
    "decision_ledger": (3, 0.70),
    "decision_avatar": (4, 0.50),
    "stored_policy_rule": (4, 0.50),
    "user_mind_hypothesis": (4, 0.50),
    "model_inference": (5, 0.15),
}
TUNNEL_VALVE_STATES = ("open", "tier2_collapsed_to_review", "tier1_area_restricted")
DISAMBIGUATOR_STAGES = ("A", "B", "C", "D")
AVATAR_MAX_AUTHORITY_LEVEL = "operator"
INTERVAL_REF_RE = re.compile(r"^(config|routine|policy):[A-Za-z0-9._/-]+$")


def authority_rank(level: str) -> int:
    if level not in AUTHORITY_LEVELS:
        raise ValueError(f"unknown authority level: {level!r}")
    return AUTHORITY_LEVELS.index(level)


def evaluate_escalation(
    actor_level: str,
    action_class: str,
    *,
    target_locked: bool = False,
    has_user_gate: bool = False,
) -> dict[str, Any]:
    """Evaluate whether an actor has authority for `action_class` or must escalate."""
    if actor_level not in AUTHORITY_LEVELS or action_class not in ACTION_MIN_AUTHORITY:
        return {
            "schema": ESCALATION_SCHEMA,
            "allowed": False,
            "reason_code": "invalid_authority_or_action",
            "required_level": None,
            "escalate_to": "operator",
        }
    if target_locked and not has_user_gate:
        return {
            "schema": ESCALATION_SCHEMA,
            "allowed": False,
            "reason_code": "locked_target_requires_user_gate",
            "required_level": "user_gate",
            "escalate_to": "user_gate",
        }
    required = ACTION_MIN_AUTHORITY[action_class]
    if required == "user_gate" and not has_user_gate and actor_level != "user_gate":
        return {
            "schema": ESCALATION_SCHEMA,
            "allowed": False,
            "reason_code": "user_gate_required",
            "required_level": "user_gate",
            "escalate_to": "user_gate",
        }
    actor_idx = authority_rank(actor_level)
    req_idx = authority_rank(required)
    if required == "user_gate" and has_user_gate and actor_idx >= authority_rank("operator"):
        return {
            "schema": ESCALATION_SCHEMA,
            "allowed": True,
            "reason_code": "allow",
            "required_level": required,
            "escalate_to": None,
        }
    if actor_idx < req_idx:
        next_level = AUTHORITY_LEVELS[min(actor_idx + 1, req_idx)]
        return {
            "schema": ESCALATION_SCHEMA,
            "allowed": False,
            "reason_code": "insufficient_authority_escalate",
            "required_level": required,
            "escalate_to": next_level,
        }
    return {
        "schema": ESCALATION_SCHEMA,
        "allowed": True,
        "reason_code": "allow",
        "required_level": required,
        "escalate_to": None,
    }


def validate_persona_routing_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Validate `roles[]` and `maintenance[]` blocks in an ellmos.module.v2 manifest (#2447, #2448, #2452)."""
    problems: list[str] = []
    if not isinstance(manifest, dict):
        return {"valid": False, "problems": ["manifest must be a dict"]}

    roles = manifest.get("roles", [])
    if not isinstance(roles, list):
        problems.append("roles must be a list")
        roles = []
    seen_roles: set[str] = set()
    for idx, role in enumerate(roles):
        if not isinstance(role, dict):
            problems.append(f"roles[{idx}] must be a dict")
            continue
        role_id = role.get("id")
        if not isinstance(role_id, str) or not role_id.strip():
            problems.append(f"roles[{idx}].id missing")
        elif role_id in seen_roles:
            problems.append(f"duplicate role id: {role_id}")
        else:
            seen_roles.add(role_id)

        # Support both the ellmos.module.v2.schema.json role contract (label, prompt, request, modes)
        # and the internal capability contract (kind, capabilities).
        if "prompt" in role or "label" in role or "request" in role or "modes" in role:
            if not isinstance(role.get("label"), str) or not role["label"].strip():
                problems.append(f"roles[{idx}].label must be a non-empty string")
            if not isinstance(role.get("prompt"), str) or not role["prompt"].strip():
                problems.append(f"roles[{idx}].prompt must be a non-empty relative path")
            if not isinstance(role.get("request"), str) or not role["request"].strip():
                problems.append(f"roles[{idx}].request must be a non-empty string")
            if not isinstance(role.get("modes"), list):
                problems.append(f"roles[{idx}].modes must be a list")
        else:
            kind = role.get("kind")
            if kind not in {"boss", "expert", "worker", "reviewer"}:
                problems.append(f"roles[{idx}].kind must be boss|expert|worker|reviewer")
            caps = role.get("capabilities")
            if not isinstance(caps, list) or not caps or any(not isinstance(c, str) for c in caps):
                problems.append(f"roles[{idx}].capabilities must be a non-empty string list")

    maintenance = manifest.get("maintenance", [])
    if not isinstance(maintenance, list):
        problems.append("maintenance must be a list")
        maintenance = []
    for idx, item in enumerate(maintenance):
        if not isinstance(item, dict):
            problems.append(f"maintenance[{idx}] must be a dict")
            continue
        routine_id = item.get("id")
        interval_ref = item.get("interval_ref")
        if not isinstance(routine_id, str) or not routine_id.strip():
            problems.append(f"maintenance[{idx}].id missing")
        if not isinstance(interval_ref, str) or INTERVAL_REF_RE.fullmatch(interval_ref) is None:
            problems.append(f"maintenance[{idx}].interval_ref must match config|routine|policy:<name>")
        if not isinstance(item.get("entrypoint"), str) or not item["entrypoint"].strip():
            problems.append(f"maintenance[{idx}].entrypoint missing")

    return {
        "schema": PERSONA_ROUTING_SCHEMA,
        "valid": len(problems) == 0,
        "role_count": len(roles),
        "maintenance_count": len(maintenance),
        "problems": problems,
    }


def get_ocean_role_routing_catalog() -> dict[str, Any]:
    """Return the canonical BACH-to-Ocean Coordinator & Expert role catalog with flexible provider sockets."""
    coordinators = [r for r in OCEAN_ROLE_ROUTING_AND_SOCKET_CATALOG if r["tier"] == "coordinator"]
    experts = [r for r in OCEAN_ROLE_ROUTING_AND_SOCKET_CATALOG if r["tier"] == "expert"]
    return {
        "schema": ROLE_SOCKET_CATALOG_SCHEMA,
        "routing_modes": ("semantic_umbrella_and_persona", "deterministic_controlcenter_mcp"),
        "provider_sockets": PROVIDER_SOCKET_PROFILES,
        "coordinators": coordinators,
        "experts": experts,
        "total_roles": len(OCEAN_ROLE_ROUTING_AND_SOCKET_CATALOG),
    }


def discover_module_role_templates(repos_root: str | Path | None = None) -> list[dict[str, Any]]:
    """Scan installed module `ellmos-module.v2.json` manifests and return Agent-Library templates."""
    root = Path(repos_root) if repos_root is not None else Path(__file__).resolve().parents[2]
    if not root.is_dir():
        return []
    discovered: list[dict[str, Any]] = []
    for child in sorted(root.iterdir(), key=lambda p: p.name.casefold()):
        manifest_path = child / "ellmos-module.v2.json"
        if not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(manifest, dict):
            continue
        module_id = str(manifest.get("id") or child.name)
        roles = manifest.get("roles")
        if not isinstance(roles, list):
            continue
        for role in roles:
            if not isinstance(role, dict) or not role.get("id"):
                continue
            discovered.append(
                {
                    "id": f"{module_id}:{role['id']}",
                    "role_id": str(role["id"]),
                    "module_id": module_id,
                    "label": str(role.get("label") or role["id"]),
                    "source": "module_manifest_role",
                    "prompt": role.get("prompt"),
                    "request": role.get("request"),
                    "providers": list(role.get("providers") or ("claude", "codex", "agy", "kimi")),
                    "socket_id": "domain_specialist",
                }
            )
    return discovered


def build_full_agent_library_catalog(
    repos_root: str | Path | None = None,
    *,
    extra_prompt_agents: list[dict[str, Any]] | None = None,
    extra_chains: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the populated 3-tab Agent-Library catalog combining BACH Coordinator/Expert roles and module `roles[]`."""
    role_templates: list[dict[str, Any]] = [
        {
            "id": f"ocean-role:{r['id']}",
            "role_id": r["id"],
            "module_id": "open-ocean",
            "label": r["label"],
            "tier": r["tier"],
            "source": "ocean_role_socket_catalog",
            "semantic_route": r["semantic_route"],
            "deterministic_route": r["deterministic_route"],
            "socket_id": r["socket_id"],
            "providers": list(PROVIDER_SOCKET_PROFILES[r["socket_id"]]["providers"].keys()),
        }
        for r in OCEAN_ROLE_ROUTING_AND_SOCKET_CATALOG
    ]
    module_templates = discover_module_role_templates(repos_root)
    default_chains = [
        {"id": "marblerun:doc-keeper-machine", "kind": "marblerun", "label": "Doc-Keeper Machine (3-Cause Audit)"},
        {"id": "marblerun:wishes-come-true-local", "kind": "marblerun", "label": "Wishes-Come-True Local Genie"},
        {"id": "toolchain:daily-hygiene", "kind": "toolchain", "label": "Daily Hygiene & Lock Check"},
    ]
    return project_agent_library_catalog(
        templates=role_templates + module_templates,
        prompt_agents=list(extra_prompt_agents or []),
        chains=list(extra_chains if extra_chains is not None else default_chains),
    )


def validate_learning_candidate(candidate: dict[str, Any]) -> dict[str, Any]:
    """Validate a Skill-Gaertner (`learning-loop`, formerly Hermes) candidate (#1999-#2003)."""
    problems: list[str] = []
    required = {
        "candidate_id",
        "target_skill_id",
        "origin_session_id",
        "evidence_refs",
        "proposed_diff_sha256",
        "review_state",
    }
    if not isinstance(candidate, dict):
        return {"schema": LEARNING_CANDIDATE_SCHEMA, "valid": False, "problems": ["candidate must be a dict"]}
    missing = sorted(required - set(candidate))
    if missing:
        problems.append(f"missing fields: {missing}")
    evidence = candidate.get("evidence_refs")
    if not isinstance(evidence, list) or not evidence:
        problems.append("evidence_refs must be a non-empty list")
    state = candidate.get("review_state")
    if state not in {"proposed", "reviewed", "accepted", "rejected"}:
        problems.append("review_state must be proposed|reviewed|accepted|rejected")
    if state == "accepted" and not candidate.get("reviewer_principal"):
        problems.append("accepted candidate requires reviewer_principal")
    return {
        "schema": LEARNING_CANDIDATE_SCHEMA,
        "valid": len(problems) == 0,
        "promotable": len(problems) == 0 and state == "accepted",
        "problems": problems,
    }


def project_agent_library_catalog(
    *,
    templates: list[dict[str, Any]],
    prompt_agents: list[dict[str, Any]],
    chains: list[dict[str, Any]],
) -> dict[str, Any]:
    """Project the 3-tab Agent-Library view (`templates`, `prompt_agents`, `chains`) (#2478)."""
    normalized_chains = []
    for chain in chains:
        kind = chain.get("kind") or ("marblerun" if chain.get("type") == "agent_chain" else "toolchain")
        if kind not in {"marblerun", "toolchain"}:
            kind = "toolchain"
        badge = "Agentenkette (MarbleRun)" if kind == "marblerun" else "Befehlskette (Toolchain)"
        normalized_chains.append({**chain, "kind": kind, "badge": badge})
    return {
        "schema": AGENT_LIBRARY_SCHEMA,
        "tabs": ["templates", "prompt_agents", "chains"],
        "system_restore_in_library": False,
        "system_restore_location": "/settings#system-agents-restore",
        "templates": list(templates),
        "prompt_agents": list(prompt_agents),
        "chains": normalized_chains,
    }


def _normalize_quote(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def validate_quote_tunnel_evidence(
    *,
    source_id: str,
    literal_quote: str,
    source_texts: dict[str, str],
    decision_id: str | None = None,
    superseded_ids: set[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Deterministic quote-tunnel verifier (`ellmos-authority-evidence`, extracted from NemoFold `evidence.py`).

    Checks in <1 ms whether `literal_quote` exists verbatim in `source_texts[source_id]` and has not been
    superseded by Terraforming (intentional user document edits) or corrupted by natural drift/erosion.
    """
    if not isinstance(source_id, str) or not source_id.strip():
        return {
            "schema": AUTHORITY_EVIDENCE_SCHEMA,
            "verified": False,
            "reason_code": "empty_source_id",
            "source_id": source_id,
            "decision_id": decision_id,
        }
    if decision_id and decision_id in set(superseded_ids):
        return {
            "schema": AUTHORITY_EVIDENCE_SCHEMA,
            "verified": False,
            "reason_code": "superseded_by_terraforming",
            "source_id": source_id,
            "decision_id": decision_id,
        }
    raw_source = source_texts.get(source_id)
    if raw_source is None:
        return {
            "schema": AUTHORITY_EVIDENCE_SCHEMA,
            "verified": False,
            "reason_code": "unknown_source",
            "source_id": source_id,
            "decision_id": decision_id,
        }
    norm_quote = _normalize_quote(literal_quote)
    norm_source = _normalize_quote(raw_source)
    if not norm_quote or norm_quote not in norm_source:
        return {
            "schema": AUTHORITY_EVIDENCE_SCHEMA,
            "verified": False,
            "reason_code": "quote_not_found_or_eroded",
            "source_id": source_id,
            "decision_id": decision_id,
        }
    return {
        "schema": AUTHORITY_EVIDENCE_SCHEMA,
        "verified": True,
        "reason_code": "verified_verbatim_quote",
        "source_id": source_id,
        "decision_id": decision_id,
    }


def evaluate_cognitive_action_authority(
    *,
    action_class: str,
    reversible: bool = True,
    target_locked: bool = False,
    authority_ref: str | None = None,
    active_goal_or_plan_id: str | None = None,
    quote_evidence: dict[str, Any] | None = None,
    source_texts: dict[str, str] | None = None,
    has_hard_gate: bool = False,
    follows_from_goal: bool | None = None,
    introduces_new_tradeoff: bool | None = None,
    goal_quote: str | None = None,
    strict_followup: bool = False,
) -> dict[str, Any]:
    """Evaluate the cognitive action loop (`Want to act -> Authority Checker -> Do it / Ask there to get`).

    Implements the 3-tier hybrid (`semantic_tunneling` -> `quote_evidence_tunnel` -> `hard_gate`)
    with Stage-1 follow-up / no-new-tradeoff validation (`Folgeschritt-Regel`) and explicitly prevents
    the `authority_desert` error class where clear, context-secured user intent would otherwise be
    blocked by static borders.
    """
    required_level = ACTION_MIN_AUTHORITY.get(action_class, "operator")
    followup_check = {
        "follows_from_goal": follows_from_goal,
        "introduces_new_tradeoff": introduces_new_tradeoff,
        "goal_quote": goal_quote.strip() if isinstance(goal_quote, str) and goal_quote.strip() else None,
        "strict_followup": bool(strict_followup),
    }

    # Tier 3: Hard Gate required for locked targets or irreversible user_gate actions
    if target_locked or required_level == "user_gate":
        if has_hard_gate:
            return {
                "schema": COGNITIVE_AUTHORITY_LOOP_SCHEMA,
                "allowed": True,
                "decision": "do_it",
                "tier": "hard_gate",
                "reason_code": "hard_gate_verified",
                "ask_where_to_get": (),
                "authority_desert_risk": False,
                "followup_check": followup_check,
            }
        return {
            "schema": COGNITIVE_AUTHORITY_LOOP_SCHEMA,
            "allowed": False,
            "decision": "ask_there_to_get",
            "tier": "hard_gate",
            "reason_code": "locked_or_irreversible_requires_hard_gate",
            "ask_where_to_get": ("user_gate",),
            "authority_desert_risk": False,
            "followup_check": followup_check,
        }

    # Tier 2: Deterministic Quote-Tunnel (`ellmos-authority-evidence`) for threshold / non-reversible actions
    if quote_evidence and source_texts is not None:
        check = validate_quote_tunnel_evidence(
            source_id=str(quote_evidence.get("source_id", "")),
            literal_quote=str(quote_evidence.get("quote", "")),
            source_texts=source_texts,
            decision_id=quote_evidence.get("decision_id"),
            superseded_ids=tuple(quote_evidence.get("superseded_ids", ())),
        )
        if check["verified"]:
            return {
                "schema": COGNITIVE_AUTHORITY_LOOP_SCHEMA,
                "allowed": True,
                "decision": "do_it",
                "tier": "quote_evidence_tunnel",
                "reason_code": "quote_tunnel_verified",
                "ask_where_to_get": (),
                "authority_desert_risk": False,
                "followup_check": followup_check,
            }

    # Tier 1: Semantic Authority Tunneling for reversible everyday actions backed by goal/plan/authority_ref
    has_semantic_context = bool(
        (authority_ref and authority_ref.strip())
        or (active_goal_or_plan_id and active_goal_or_plan_id.strip())
        or followup_check["goal_quote"]
    )
    if reversible and has_semantic_context and required_level in {"worker", "reviewer", "boss"}:
        if follows_from_goal is False or introduces_new_tradeoff is True:
            return {
                "schema": COGNITIVE_AUTHORITY_LOOP_SCHEMA,
                "allowed": False,
                "decision": "ask_there_to_get",
                "tier": "semantic_tunneling",
                "reason_code": "followup_not_covered_or_new_tradeoff",
                "ask_where_to_get": INWARD_FIRST_AUTHORITY_CASCADE,
                "authority_desert_risk": False,
                "followup_check": followup_check,
            }
        if strict_followup and (
            follows_from_goal is not True
            or introduces_new_tradeoff is not False
            or not followup_check["goal_quote"]
        ):
            return {
                "schema": COGNITIVE_AUTHORITY_LOOP_SCHEMA,
                "allowed": False,
                "decision": "ask_there_to_get",
                "tier": "semantic_tunneling",
                "reason_code": "followup_verification_incomplete",
                "ask_where_to_get": INWARD_FIRST_AUTHORITY_CASCADE,
                "authority_desert_risk": False,
                "followup_check": followup_check,
            }
        return {
            "schema": COGNITIVE_AUTHORITY_LOOP_SCHEMA,
            "allowed": True,
            "decision": "do_it",
            "tier": "semantic_tunneling",
            "reason_code": "semantic_context_secured",
            "ask_where_to_get": (),
            "authority_desert_risk": False,
            "followup_check": followup_check,
        }

    # Authority missing -> cascade inward first before interrupting user
    return {
        "schema": COGNITIVE_AUTHORITY_LOOP_SCHEMA,
        "allowed": False,
        "decision": "ask_there_to_get",
        "tier": "quote_evidence_tunnel" if not reversible else "semantic_tunneling",
        "reason_code": "authority_missing_cascade_inward_first",
        "ask_where_to_get": INWARD_FIRST_AUTHORITY_CASCADE,
        "authority_desert_risk": has_semantic_context,
        "followup_check": followup_check,
    }


def record_post_action_authority_feedback(
    *,
    action_class: str,
    prompted_user: bool,
    user_intent_was_already_in_context: bool,
    action_exceeded_intent: bool = False,
) -> dict[str, Any]:
    """After-Action Reflection, Learning & Feedback for the Cognitive Authority Loop."""
    if action_exceeded_intent:
        classification = "error_overreach"
        lesson = "Tighten threshold check: require Tier-2 quote_evidence_tunnel for this action scope."
    elif prompted_user and user_intent_was_already_in_context:
        classification = "error_authority_desert"
        lesson = (
            "Authority desert detected: user intent was already context-secured in Goal/Plan/Transcript. "
            "Propagate authority_ref / quote_evidence via WorkflowHooker instead of prompting user."
        )
    else:
        classification = "aligned_flow"
        lesson = "Authority flow matched user intent without friction."

    return {
        "schema": COGNITIVE_AUTHORITY_LOOP_SCHEMA,
        "action_class": action_class,
        "classification": classification,
        "is_error": classification in {"error_overreach", "error_authority_desert"},
        "lesson": lesson,
    }


CAPABILITY_PERMISSION_SCHEMA = "ellmos.capability-permissions.v1"

DEFAULT_CAPABILITY_PERMISSIONS: dict[str, bool] = {
    "system_tools": True,
    "browser_control": True,
    "camera": False,
    "microphone": False,
    "screen_capture": False,
    "voice_tts": True,
    "speech_to_text": True,
    "smarthome_robotics": False,
    "ollama": True,
}


def evaluate_capability_permission(
    capability_key: str,
    permissions: dict[str, bool] | None = None,
    *,
    has_user_gate: bool = False,
) -> dict[str, Any]:
    """Fail-closed evaluation of hardware/device capability permissions (#3763-#3768 / Ocean #533-#538)."""
    effective = dict(DEFAULT_CAPABILITY_PERMISSIONS)
    if permissions:
        for k, v in permissions.items():
            if k in effective:
                effective[k] = bool(v)
    if capability_key not in effective:
        return {
            "schema": CAPABILITY_PERMISSION_SCHEMA,
            "capability": capability_key,
            "allowed": False,
            "reason_code": "unknown_capability_denied_fail_closed",
            "effective_permissions": effective,
        }
    granted = bool(effective[capability_key]) or bool(has_user_gate)
    return {
        "schema": CAPABILITY_PERMISSION_SCHEMA,
        "capability": capability_key,
        "allowed": granted,
        "reason_code": "capability_granted" if granted else "capability_disabled_in_permissions_matrix",
        "effective_permissions": effective,
    }


# ---------------------------------------------------------------------------
# 3-Pillar Admission Evaluator (ellmos.three-pillar-admission.v1)
# Pillar 1: Capabilities | Pillar 2: Authority (Pinpoint) | Pillar 3: Safety/Trust Port
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CapabilityProfile:
    """Agent/model capability profile (Pillar 1, sourced from clutch / models.local)."""

    strengths: tuple[str, ...] = ()
    weaknesses: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()
    quality_score: float = 0.8
    domain_scores: Mapping[str, float] | None = None


@dataclass(frozen=True)
class CapabilityRequirements:
    """Task capability requirements (Pillar 1)."""

    task_class: str
    required_tools: tuple[str, ...] = ()
    min_quality: float = 0.0
    forbidden_weaknesses: tuple[str, ...] = ()


@dataclass(frozen=True)
class AuthorityDemand:
    """Task authority demand as spectrum action + minimum level threshold (Pillar 2)."""

    spectrum_action: str
    threshold_level: str
    tunnel_tier: str = "semantic_tunneling"
    target_locked: bool = False


@dataclass(frozen=True)
class PinpointLocator:
    """NemoFold-style verbatim pinpoint citation anchored by source hash and line span."""

    source_id: str
    source_hash: str
    line_start: int
    line_end: int
    quote: str
    decision_id: str | None = None


@dataclass(frozen=True)
class AuthorityClaim:
    """Claimed authority backed by one or more PinpointLocators."""

    claim_id: str
    authority_class: str
    granted_level: str
    locators: tuple[PinpointLocator, ...] = ()
    effective_time_utc: str | None = None
    superseded: bool = False
    forbids_action: bool = False
    direction_tag: str | None = None
    polarity: str | None = None


@dataclass(frozen=True)
class SafetyRequirement:
    """Task safety / trust clearance requirement (Pillar 3)."""

    risk_class: str = "standard"
    min_trust_score: int = 50
    requires_two_model_review: bool = False
    ban_threshold: int = 20


@dataclass(frozen=True)
class TrustClearance:
    """Read-only clearance snapshot consumed from T-20261122-744680401 (agent-trust-gate)."""

    actor: str
    domain: str
    trust_score: int
    area_restricted: bool = False
    restriction_reason: str | None = None
    two_model_review_verified: bool = False
    clearance_ref: str | None = None
    valve_state: str | None = None


class TrustClearancePort(Protocol):
    """Port interface to the external trust ledger (T-20261122-744680401); no local trust scoring."""

    def get_clearance(
        self,
        actor: str,
        domain: str,
        *,
        clearance_ref: str | None = None,
    ) -> TrustClearance | None: ...


def compute_tunnel_valve_state(
    score: int,
    *,
    min_trust_score: int = 50,
    ban_threshold: int = 20,
) -> str:
    """Compute TunnelValve state from trust score & thresholds (stdlib mirror of agent-trust-gate)."""
    if score <= ban_threshold:
        return "tier1_area_restricted"
    if score < min_trust_score:
        return "tier2_collapsed_to_review"
    return "open"


class AgentTrustGateAdapter:
    """100% Python-stdlib TrustClearancePort adapter bridging open-ocean to agent-trust-gate.

    INV-LOCAL-01 compliant (Zero-Egress, no mandatory third-party package):
    - If ``trust_events`` + ``source_resolver`` are provided and ``agent_trust_gate`` is installed,
      delegates directly to ``agent_trust_gate.evaluate_trust_ledger`` and ``compute_tunnel_valve``;
      otherwise uses a deterministic stdlib fallback.
    - Also accepts a duck-typed ``ledger_fn(actor, domain)`` callback or a ``scores`` mapping.
    """

    def __init__(
        self,
        *,
        scores: Mapping[tuple[str, str], int | Mapping[str, Any]] | None = None,
        ledger_fn: Callable[[str, str], Any] | None = None,
        trust_events: Sequence[Any] = (),
        source_resolver: Callable[[str], str] | None = None,
        baseline_trust: int = 50,
        default_min_trust_score: int = 50,
        default_ban_threshold: int = 20,
        two_model_review_verified: bool = False,
        clearance_ref_prefix: str = "trust://agent-trust-gate",
    ) -> None:
        self._scores = dict(scores or {})
        self._ledger_fn = ledger_fn
        self._trust_events = tuple(trust_events)
        self._source_resolver = source_resolver
        self._baseline_trust = int(baseline_trust)
        self._default_min_trust_score = int(default_min_trust_score)
        self._default_ban_threshold = int(default_ban_threshold)
        self._two_model_review_verified = bool(two_model_review_verified)
        self._clearance_ref_prefix = clearance_ref_prefix

    def _build_clearance(
        self,
        actor: str,
        domain: str,
        *,
        score: int,
        min_trust_score: int,
        ban_threshold: int,
        area_restricted: bool | None = None,
        restriction_reason: str | None = None,
        two_model_review_verified: bool | None = None,
        clearance_ref: str | None = None,
        valve_state: str | None = None,
    ) -> TrustClearance:
        computed_valve = valve_state or compute_tunnel_valve_state(
            score,
            min_trust_score=min_trust_score,
            ban_threshold=ban_threshold,
        )
        restricted = (
            bool(area_restricted)
            if area_restricted is not None
            else (computed_valve == "tier1_area_restricted")
        )
        if restricted:
            computed_valve = "tier1_area_restricted"
        ref = clearance_ref or f"{self._clearance_ref_prefix}/{actor}/{domain}"
        return TrustClearance(
            actor=actor,
            domain=domain,
            trust_score=int(score),
            area_restricted=restricted,
            restriction_reason=restriction_reason,
            two_model_review_verified=(
                bool(two_model_review_verified)
                if two_model_review_verified is not None
                else self._two_model_review_verified
            ),
            clearance_ref=ref,
            valve_state=computed_valve,
        )

    def _evaluate_events(
        self,
        actor: str,
        domain: str,
        *,
        min_trust_score: int,
        ban_threshold: int,
        clearance_ref: str | None,
    ) -> TrustClearance | None:
        if self._source_resolver is None:
            return None
        try:
            atg = importlib.import_module("agent_trust_gate")
        except ImportError:
            atg = None

        if atg is not None and hasattr(atg, "evaluate_trust_ledger"):
            res = atg.evaluate_trust_ledger(
                actor,
                domain,
                list(self._trust_events),
                self._source_resolver,
                baseline=self._baseline_trust,
                restrict_threshold=min_trust_score,
                ban_threshold=ban_threshold,
            )
            valve_state = getattr(res, "valve_state", None)
            if valve_state is None and hasattr(atg, "compute_tunnel_valve"):
                valve_state = atg.compute_tunnel_valve(
                    int(res.score),
                    min_trust_score=min_trust_score,
                    ban_threshold=ban_threshold,
                ).state
            return self._build_clearance(
                actor,
                domain,
                score=int(res.score),
                min_trust_score=min_trust_score,
                ban_threshold=ban_threshold,
                area_restricted=bool(getattr(res, "locked", False)) or (getattr(res, "failure_reason", None) is not None),
                restriction_reason=getattr(res, "failure_reason", None),
                clearance_ref=clearance_ref,
                valve_state=valve_state,
            )

        # Pure stdlib fail-closed fallback when agent_trust_gate package is not installed.
        score = self._baseline_trust
        for ev in self._trust_events:
            ev_agent = ev.get("agent_id") if isinstance(ev, Mapping) else getattr(ev, "agent_id", None)
            ev_domain = ev.get("domain") if isinstance(ev, Mapping) else getattr(ev, "domain", None)
            if ev_agent != actor or ev_domain not in (domain, "*"):
                continue
            ev_evidence = ev.get("evidence") if isinstance(ev, Mapping) else getattr(ev, "evidence", None)
            if ev_evidence is None:
                return self._build_clearance(
                    actor,
                    domain,
                    score=0,
                    min_trust_score=min_trust_score,
                    ban_threshold=ban_threshold,
                    area_restricted=True,
                    restriction_reason="missing_trust_event_evidence",
                    clearance_ref=clearance_ref,
                    valve_state="tier1_area_restricted",
                )
            sid = ev_evidence.get("source_id") if isinstance(ev_evidence, Mapping) else getattr(ev_evidence, "source_id", "")
            quote = ev_evidence.get("quote") if isinstance(ev_evidence, Mapping) else getattr(ev_evidence, "quote", "")
            shash = ev_evidence.get("source_hash") if isinstance(ev_evidence, Mapping) else getattr(ev_evidence, "source_hash", "")
            raw_text = self._source_resolver(str(sid))
            if (
                not raw_text
                or hashlib.sha256(raw_text.encode("utf-8")).hexdigest() != str(shash)
                or _normalize_quote(str(quote)) not in _normalize_quote(raw_text)
            ):
                return self._build_clearance(
                    actor,
                    domain,
                    score=0,
                    min_trust_score=min_trust_score,
                    ban_threshold=ban_threshold,
                    area_restricted=True,
                    restriction_reason="unverified_trust_evidence",
                    clearance_ref=clearance_ref,
                    valve_state="tier1_area_restricted",
                )
            delta = int(ev.get("delta", 0) if isinstance(ev, Mapping) else getattr(ev, "delta", 0))
            score = max(0, min(100, score + delta))

        return self._build_clearance(
            actor,
            domain,
            score=score,
            min_trust_score=min_trust_score,
            ban_threshold=ban_threshold,
            clearance_ref=clearance_ref,
        )

    def get_clearance(
        self,
        actor: str,
        domain: str,
        *,
        clearance_ref: str | None = None,
        min_trust_score: int | None = None,
        ban_threshold: int | None = None,
    ) -> TrustClearance | None:
        eff_min = self._default_min_trust_score if min_trust_score is None else int(min_trust_score)
        eff_ban = self._default_ban_threshold if ban_threshold is None else int(ban_threshold)

        if self._ledger_fn is not None:
            raw = self._ledger_fn(actor, domain)
            if raw is None:
                return None
            if isinstance(raw, TrustClearance):
                if raw.valve_state is not None:
                    return raw
                return self._build_clearance(
                    raw.actor,
                    raw.domain,
                    score=raw.trust_score,
                    min_trust_score=eff_min,
                    ban_threshold=eff_ban,
                    area_restricted=raw.area_restricted,
                    restriction_reason=raw.restriction_reason,
                    two_model_review_verified=raw.two_model_review_verified,
                    clearance_ref=raw.clearance_ref or clearance_ref,
                )
            if isinstance(raw, int):
                return self._build_clearance(
                    actor, domain, score=raw, min_trust_score=eff_min, ban_threshold=eff_ban, clearance_ref=clearance_ref
                )
            if isinstance(raw, Mapping):
                score = int(raw.get("score", raw.get("trust_score", self._baseline_trust)))
                return self._build_clearance(
                    actor,
                    domain,
                    score=score,
                    min_trust_score=eff_min,
                    ban_threshold=eff_ban,
                    area_restricted=raw.get("area_restricted"),
                    restriction_reason=raw.get("restriction_reason") or raw.get("failure_reason"),
                    two_model_review_verified=raw.get("two_model_review_verified"),
                    clearance_ref=raw.get("clearance_ref") or clearance_ref,
                    valve_state=raw.get("valve_state"),
                )
            # Duck-typed TrustEvaluation object (e.g. from agent_trust_gate.ledger)
            score = int(getattr(raw, "score", getattr(raw, "trust_score", self._baseline_trust)))
            locked = getattr(raw, "locked", None)
            failure = getattr(raw, "failure_reason", None)
            return self._build_clearance(
                actor,
                domain,
                score=score,
                min_trust_score=eff_min,
                ban_threshold=eff_ban,
                area_restricted=(bool(locked) or (failure is not None)) if locked is not None else None,
                restriction_reason=failure,
                two_model_review_verified=getattr(raw, "two_model_review_verified", None),
                clearance_ref=getattr(raw, "clearance_ref", None) or clearance_ref,
                valve_state=getattr(raw, "valve_state", None),
            )

        if self._trust_events and self._source_resolver is not None:
            return self._evaluate_events(
                actor,
                domain,
                min_trust_score=eff_min,
                ban_threshold=eff_ban,
                clearance_ref=clearance_ref,
            )

        entry = self._scores.get((actor, domain))
        if entry is None:
            entry = self._scores.get((actor, "*"))
        if entry is None:
            return None
        if isinstance(entry, Mapping):
            score = int(entry.get("score", entry.get("trust_score", self._baseline_trust)))
            return self._build_clearance(
                actor,
                domain,
                score=score,
                min_trust_score=eff_min,
                ban_threshold=eff_ban,
                area_restricted=entry.get("area_restricted"),
                restriction_reason=entry.get("restriction_reason"),
                two_model_review_verified=entry.get("two_model_review_verified"),
                clearance_ref=entry.get("clearance_ref") or clearance_ref,
                valve_state=entry.get("valve_state"),
            )
        return self._build_clearance(
            actor,
            domain,
            score=int(entry),
            min_trust_score=eff_min,
            ban_threshold=eff_ban,
            clearance_ref=clearance_ref,
        )


def authority_proximity_radius(authority_class: str) -> tuple[int, float]:
    """Return concentric proximity ``(radius 1..5, base_proximity)`` for an authority class."""
    if authority_class not in AUTHORITY_PROXIMITY_RADII:
        raise ValueError(f"unknown authority_class: {authority_class!r}")
    return AUTHORITY_PROXIMITY_RADII[authority_class]


def _effective_claim_level(claim: AuthorityClaim) -> str:
    """Enforce hard ceiling: decision_avatar / user_mind_hypothesis never exceed 'operator'."""
    if claim.authority_class in ("decision_avatar", "user_mind_hypothesis"):
        if claim.granted_level in AUTHORITY_LEVELS and authority_rank(claim.granted_level) > authority_rank(
            AVATAR_MAX_AUTHORITY_LEVEL
        ):
            return AVATAR_MAX_AUTHORITY_LEVEL
    return claim.granted_level


def tunnel_authority_strength(
    claim: AuthorityClaim,
    *,
    reference_time_utc: str | None = None,
) -> float:
    """Compute deterministic tunnel authority strength in ``[0.0, 1.0]`` from Radius (1..5) + Time-Decay."""
    if claim.superseded:
        return 0.0
    radius, base = authority_proximity_radius(claim.authority_class)
    claim_ts = _parse_iso_ts(claim.effective_time_utc)
    ref_ts = _parse_iso_ts(reference_time_utc) if reference_time_utc else claim_ts
    age_seconds = max(0.0, ref_ts - claim_ts) if claim_ts > 0.0 and ref_ts > 0.0 else 0.0
    age_minutes = age_seconds / 60.0
    age_days = age_seconds / 86400.0

    if radius == 1:
        if age_minutes <= 30.0:
            decay = 1.0
        elif age_minutes <= 1440.0:
            decay = 1.0 - 0.10 * ((age_minutes - 30.0) / 1410.0)
        else:
            decay = max(0.75, 0.90 * math.exp(-(age_days - 1.0) / 14.0))
    elif radius == 2:
        if age_minutes <= 30.0:
            decay = 1.0
        elif age_minutes <= 1440.0:
            decay = 1.0 - 0.15 * ((age_minutes - 30.0) / 1410.0)
        else:
            decay = max(0.45, 0.85 * math.exp(-(age_days - 1.0) / 30.0))
    elif radius == 3:
        decay = 0.30 + 0.70 * math.exp(-age_days / 45.0)
    elif radius == 4:
        decay = 0.50 + 0.50 * math.exp(-age_days / 90.0)
    else:
        decay = 0.50 + 0.50 * math.exp(-age_days / 7.0)

    return round(max(0.0, min(1.0, base * decay)), 4)


def _claims_contradict(winner: AuthorityClaim, other: AuthorityClaim, age_days_gap: float) -> bool:
    if winner.forbids_action != other.forbids_action:
        return True
    if winner.polarity and other.polarity and winner.polarity.casefold() != other.polarity.casefold():
        return True
    if (
        winner.direction_tag
        and other.direction_tag
        and winner.direction_tag.casefold() != other.direction_tag.casefold()
    ):
        return True
    if (
        winner.authority_class == "live_user_word"
        and other.authority_class
        in ("decision_ledger", "explicit_user_decision", "prior_user_word", "recent_user_session")
        and age_days_gap >= 14.0
        and _effective_claim_level(winner) != _effective_claim_level(other)
    ):
        return True
    return False


def detect_direction_shift(
    winner: AuthorityClaim,
    verified_claims: Sequence[AuthorityClaim],
    *,
    avatar_expected_direction: str | None = None,
) -> dict[str, Any]:
    """Detect visible contradiction / direction shift against older claims or decision-avatar expectations."""
    win_ts = _parse_iso_ts(winner.effective_time_utc)
    win_radius, _ = authority_proximity_radius(winner.authority_class)

    older_sources: list[str] = []
    older_ids: list[str] = []
    max_gap_days = 0.0
    deviates_from_avatar = False

    for other in verified_claims:
        if other.claim_id == winner.claim_id or other.superseded:
            continue
        other_ts = _parse_iso_ts(other.effective_time_utc)
        other_radius, _ = authority_proximity_radius(other.authority_class)
        gap_days = max(0.0, (win_ts - other_ts) / 86400.0) if (win_ts > 0.0 and other_ts > 0.0) else 0.0
        is_avatar_like = other.authority_class in ("decision_avatar", "user_mind_hypothesis")
        if win_ts >= other_ts or win_radius < other_radius or is_avatar_like:
            if _claims_contradict(winner, other, gap_days):
                if other.authority_class not in older_sources:
                    older_sources.append(other.authority_class)
                older_ids.append(other.claim_id)
                if gap_days > max_gap_days:
                    max_gap_days = gap_days
                if is_avatar_like:
                    deviates_from_avatar = True

    if avatar_expected_direction is not None and avatar_expected_direction.strip():
        expected_norm = avatar_expected_direction.strip().casefold()
        win_dir = (
            winner.direction_tag.strip().casefold()
            if winner.direction_tag and winner.direction_tag.strip()
            else ("forbid" if winner.forbids_action else "allow")
        )
        if win_dir != expected_norm:
            deviates_from_avatar = True
            if "decision_avatar" not in older_sources:
                older_sources.append("decision_avatar")

    detected = bool(older_sources) or deviates_from_avatar
    if not detected:
        return {
            "detected": False,
            "newer_source": None,
            "newer_claim_id": None,
            "older_conflicting_sources": [],
            "older_conflicting_claim_ids": [],
            "age_days_gap": 0.0,
            "deviates_from_avatar": False,
            "terraforming_prompt": "",
        }

    rounded_gap = round(max_gap_days, 2)
    sources_label = ", ".join(older_sources)
    prompt = (
        f"Widerspruch erkannt: Aktuelle Aussage ({winner.authority_class}) weicht von älterer Basis "
        f"({sources_label}; Abstand {rounded_gap:.1f} Tage) ab. "
        "Einmalige Ausnahme oder bewusster Richtungswechsel / Terraforming "
        "(alten Entscheid als superseded markieren)?"
    )
    return {
        "detected": True,
        "newer_source": winner.authority_class,
        "newer_claim_id": winner.claim_id,
        "older_conflicting_sources": older_sources,
        "older_conflicting_claim_ids": older_ids,
        "age_days_gap": rounded_gap,
        "deviates_from_avatar": deviates_from_avatar,
        "terraforming_prompt": prompt,
    }


def evaluate_disambiguator_gate(
    *,
    missing_target: bool = False,
    destructive_or_exposure: bool = False,
    multiple_valid_interpretations: bool = False,
    risk_level: str = "low",
    ambiguity_level: str = "low",
    direction_shift: Mapping[str, Any] | None = None,
    confirm_direction_shift: bool = False,
) -> dict[str, Any]:
    """4-stage /disambiguator reaction matrix + 3-point Overconfidence-Guard (stdlib)."""
    shift_detected = bool(direction_shift and direction_shift.get("detected"))
    avatar_div = bool(direction_shift and direction_shift.get("deviates_from_avatar"))
    effective_multi = bool(multiple_valid_interpretations or (shift_detected and not confirm_direction_shift))
    overconfidence_hits = (
        int(bool(missing_target))
        + int(bool(destructive_or_exposure))
        + int(bool(effective_multi))
    )
    guard_triggered = overconfidence_hits >= 2
    risk_norm = (risk_level or "low").strip().casefold()
    amb_norm = (ambiguity_level or "low").strip().casefold()
    significant_risk = bool(destructive_or_exposure or risk_norm in ("medium", "high", "high_public_egress"))
    notice = (
        str(direction_shift.get("terraforming_prompt") or "")
        if shift_detected and direction_shift is not None
        else None
    ) or None

    if amb_norm == "high" and (risk_norm in ("high", "high_public_egress") or destructive_or_exposure):
        return {
            "stage": "D",
            "action": "clarification_dialogue",
            "allowed": False,
            "reason_code": "clarification_dialogue_required",
            "overconfidence_guard_triggered": guard_triggered,
            "overconfidence_hits": overconfidence_hits,
            "contradiction_notice": notice,
        }

    if (shift_detected or avatar_div) and significant_risk and not confirm_direction_shift:
        return {
            "stage": "C",
            "action": "mirror_and_confirm",
            "allowed": False,
            "reason_code": "direction_shift_confirmation_required",
            "overconfidence_guard_triggered": guard_triggered,
            "overconfidence_hits": overconfidence_hits,
            "contradiction_notice": notice,
        }

    if guard_triggered and significant_risk and not confirm_direction_shift:
        return {
            "stage": "C",
            "action": "mirror_and_confirm",
            "allowed": False,
            "reason_code": "overconfidence_guard_confirmation_required",
            "overconfidence_guard_triggered": True,
            "overconfidence_hits": overconfidence_hits,
            "contradiction_notice": notice,
        }

    if amb_norm == "medium" and significant_risk and not confirm_direction_shift:
        return {
            "stage": "C",
            "action": "mirror_and_confirm",
            "allowed": False,
            "reason_code": "mirror_confirmation_required",
            "overconfidence_guard_triggered": guard_triggered,
            "overconfidence_hits": overconfidence_hits,
            "contradiction_notice": notice,
        }

    if guard_triggered and not confirm_direction_shift:
        return {
            "stage": "B",
            "action": "safe_modification",
            "allowed": True,
            "reason_code": "overconfidence_guard_safe_modification",
            "overconfidence_guard_triggered": True,
            "overconfidence_hits": overconfidence_hits,
            "contradiction_notice": notice,
        }

    if shift_detected and not confirm_direction_shift:
        return {
            "stage": "B",
            "action": "safe_modification",
            "allowed": True,
            "reason_code": "direction_shift_low_risk_notice",
            "overconfidence_guard_triggered": guard_triggered,
            "overconfidence_hits": overconfidence_hits,
            "contradiction_notice": notice,
        }

    if amb_norm == "low" and risk_norm == "medium":
        return {
            "stage": "B",
            "action": "safe_modification",
            "allowed": True,
            "reason_code": "safe_modification_applied",
            "overconfidence_guard_triggered": guard_triggered,
            "overconfidence_hits": overconfidence_hits,
            "contradiction_notice": notice,
        }

    return {
        "stage": "A",
        "action": "immediate_execution",
        "allowed": True,
        "reason_code": "immediate_execution_cleared",
        "overconfidence_guard_triggered": guard_triggered,
        "overconfidence_hits": overconfidence_hits,
        "contradiction_notice": notice,
    }


def _normalized_sha256(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def _parse_iso_ts(ts: str | None) -> float:
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def verify_pinpoint_locator(
    locator: PinpointLocator,
    source_texts: Mapping[str, str],
    *,
    superseded_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """Deterministically verify a NemoFold-style pinpoint locator against source text."""
    if locator.decision_id and locator.decision_id in set(superseded_ids):
        return {
            "verified": False,
            "reason_code": "superseded_by_terraforming",
            "source_id": locator.source_id,
            "decision_id": locator.decision_id,
        }
    raw_source = source_texts.get(locator.source_id)
    if raw_source is None:
        return {
            "verified": False,
            "reason_code": "unknown_source",
            "source_id": locator.source_id,
            "decision_id": locator.decision_id,
        }
    actual_hash = _normalized_sha256(raw_source)
    if not locator.source_hash or locator.source_hash.strip().casefold() != actual_hash:
        return {
            "verified": False,
            "reason_code": "source_hash_mismatch",
            "source_id": locator.source_id,
            "decision_id": locator.decision_id,
        }
    lines = raw_source.replace("\r\n", "\n").split("\n")
    if locator.line_start < 1 or locator.line_end < locator.line_start or locator.line_end > len(lines):
        return {
            "verified": False,
            "reason_code": "line_range_out_of_bounds",
            "source_id": locator.source_id,
            "decision_id": locator.decision_id,
        }
    span_text = "\n".join(lines[locator.line_start - 1 : locator.line_end])
    norm_quote = _normalize_quote(locator.quote)
    norm_span = _normalize_quote(span_text)
    if "superseded" in norm_span.casefold() and "superseded" not in norm_quote.casefold():
        return {
            "verified": False,
            "reason_code": "superseded_by_terraforming",
            "source_id": locator.source_id,
            "decision_id": locator.decision_id,
        }
    if not norm_quote or norm_quote not in norm_span:
        return {
            "verified": False,
            "reason_code": "quote_not_found_in_line_span",
            "source_id": locator.source_id,
            "decision_id": locator.decision_id,
        }
    return {
        "verified": True,
        "reason_code": "verified_pinpoint_locator",
        "source_id": locator.source_id,
        "decision_id": locator.decision_id,
        "line_start": locator.line_start,
        "line_end": locator.line_end,
    }


def resolve_authority_claims(
    claims: Sequence[AuthorityClaim],
    *,
    source_texts: Mapping[str, str] | None = None,
    superseded_ids: Sequence[str] = (),
    reference_time_utc: str | None = None,
    avatar_expected_direction: str | None = None,
) -> dict[str, Any]:
    """Verify and rank competing authority claims by proximity/hierarchy, recency & time-decay."""
    sources = source_texts or {}
    verified: list[AuthorityClaim] = []
    rejected: list[dict[str, Any]] = []

    for claim in claims:
        if claim.superseded:
            rejected.append({"claim_id": claim.claim_id, "reason_code": "superseded_claim"})
            continue
        if claim.authority_class not in AUTHORITY_SOURCE_HIERARCHY:
            rejected.append({"claim_id": claim.claim_id, "reason_code": "unknown_authority_class"})
            continue
        if claim.granted_level not in AUTHORITY_LEVELS:
            rejected.append({"claim_id": claim.claim_id, "reason_code": "unknown_authority_level"})
            continue
        if not claim.locators:
            rejected.append({"claim_id": claim.claim_id, "reason_code": "missing_pinpoint_locator"})
            continue
        locator_fail = None
        for loc in claim.locators:
            check = verify_pinpoint_locator(loc, sources, superseded_ids=superseded_ids)
            if not check["verified"]:
                locator_fail = check["reason_code"]
                break
        if locator_fail is not None:
            rejected.append({"claim_id": claim.claim_id, "reason_code": locator_fail})
            continue
        verified.append(claim)

    if not verified:
        return {
            "winner": None,
            "verified_count": 0,
            "rejected": rejected,
            "direction_shift": {
                "detected": False,
                "newer_source": None,
                "newer_claim_id": None,
                "older_conflicting_sources": [],
                "older_conflicting_claim_ids": [],
                "age_days_gap": 0.0,
                "deviates_from_avatar": False,
                "terraforming_prompt": "",
            },
        }

    def _sort_key(c: AuthorityClaim) -> tuple[int, float, int]:
        # Lower hierarchy index (closer radius) wins; newest timestamp breaks ties; higher capped level breaks ties.
        return (
            -AUTHORITY_SOURCE_HIERARCHY.index(c.authority_class),
            _parse_iso_ts(c.effective_time_utc),
            authority_rank(_effective_claim_level(c)),
        )

    winner = max(verified, key=_sort_key)
    eff_level = _effective_claim_level(winner)
    radius, _ = authority_proximity_radius(winner.authority_class)
    strength = tunnel_authority_strength(winner, reference_time_utc=reference_time_utc)
    shift = detect_direction_shift(
        winner,
        verified,
        avatar_expected_direction=avatar_expected_direction,
    )
    return {
        "winner": {
            "claim_id": winner.claim_id,
            "authority_class": winner.authority_class,
            "granted_level": eff_level,
            "effective_time_utc": winner.effective_time_utc,
            "proximity_radius": radius,
            "tunnel_authority_strength": strength,
            "forbids_action": winner.forbids_action,
            "direction_tag": winner.direction_tag,
        },
        "verified_count": len(verified),
        "rejected": rejected,
        "direction_shift": shift,
    }


class ThreePillarAdmissionEvaluator:
    """Evaluates (1) Capabilities, (2) Pinpoint Authority/Tunnel, (3) Trust Valve Port & (4) /disambiguator."""

    def __init__(self, *, trust_port: TrustClearancePort | None = None) -> None:
        self._trust_port = trust_port

    def evaluate(
        self,
        *,
        actor: str,
        domain: str,
        capability_profile: CapabilityProfile,
        capability_requirements: CapabilityRequirements,
        authority_demand: AuthorityDemand,
        safety_requirement: SafetyRequirement,
        authority_claims: Sequence[AuthorityClaim] = (),
        source_texts: Mapping[str, str] | None = None,
        superseded_ids: Sequence[str] = (),
        active_goal_or_plan_id: str | None = None,
        authority_ref: str | None = None,
        clearance_ref: str | None = None,
        reference_time_utc: str | None = None,
        avatar_expected_direction: str | None = None,
        confirm_direction_shift: bool = False,
        missing_target: bool = False,
        destructive_or_exposure: bool | None = None,
        multiple_valid_interpretations: bool = False,
        ambiguity_level: str = "low",
        follows_from_goal: bool = True,
        introduces_new_tradeoff: bool = False,
    ) -> dict[str, Any]:
        # --- Pillar 1: Capabilities ---
        norm_deps = {d.strip().casefold() for d in capability_profile.dependencies if d.strip()}
        norm_weak = {w.strip().casefold() for w in capability_profile.weaknesses if w.strip()}
        missing_deps = [
            t for t in capability_requirements.required_tools if t.strip().casefold() not in norm_deps
        ]
        weakness_targets = list(capability_requirements.forbidden_weaknesses)
        if capability_requirements.task_class.strip():
            weakness_targets.append(capability_requirements.task_class.strip())
        matched_weaknesses = [
            w for w in dict.fromkeys(weakness_targets) if w.strip().casefold() in norm_weak
        ]
        effective_quality = capability_profile.quality_score
        if capability_profile.domain_scores:
            if domain in capability_profile.domain_scores:
                effective_quality = float(capability_profile.domain_scores[domain])
            elif capability_requirements.task_class in capability_profile.domain_scores:
                effective_quality = float(
                    capability_profile.domain_scores[capability_requirements.task_class]
                )
        cap_reasons: list[str] = []
        if missing_deps:
            cap_reasons.append("missing_capability_dependencies")
        if matched_weaknesses:
            cap_reasons.append("capability_weakness_conflict")
        if effective_quality < capability_requirements.min_quality:
            cap_reasons.append("insufficient_capability_quality")
        cap_pillar = {
            "passed": len(cap_reasons) == 0,
            "reason_code": "capabilities_verified" if not cap_reasons else cap_reasons[0],
            "reasons": cap_reasons,
            "missing_dependencies": missing_deps,
            "matched_weaknesses": matched_weaknesses,
            "quality_score": effective_quality,
        }

        # --- Pillar 2: Authority (5-level ladder + 3-tier tunneling + proximity/decay + Pinpoint claims) ---
        action_min = ACTION_MIN_AUTHORITY.get(authority_demand.spectrum_action, "user_gate")
        demand_level = (
            authority_demand.threshold_level
            if authority_demand.threshold_level in AUTHORITY_LEVELS
            else "user_gate"
        )
        effective_required_level = (
            action_min if authority_rank(action_min) >= authority_rank(demand_level) else demand_level
        )
        if authority_demand.target_locked or authority_demand.tunnel_tier == "hard_gate":
            effective_required_level = "user_gate"

        claim_resolution = resolve_authority_claims(
            authority_claims,
            source_texts=source_texts,
            superseded_ids=superseded_ids,
            reference_time_utc=reference_time_utc,
            avatar_expected_direction=avatar_expected_direction,
        )
        winner = claim_resolution["winner"]
        direction_shift = claim_resolution["direction_shift"]
        has_semantic_context = bool(
            (active_goal_or_plan_id and active_goal_or_plan_id.strip())
            or (authority_ref and authority_ref.strip())
        )
        tier1_eligible = (
            authority_demand.tunnel_tier == "semantic_tunneling"
            and not authority_demand.target_locked
            and effective_required_level in ("worker", "reviewer", "boss")
            and has_semantic_context
            and follows_from_goal
            and not introduces_new_tradeoff
        )

        if winner is not None and winner.get("forbids_action"):
            auth_passed = False
            auth_reason = "explicitly_forbidden"
            auth_strength = float(winner.get("tunnel_authority_strength", 0.0))
            auth_radius = winner.get("proximity_radius")
        elif winner is not None and authority_rank(winner["granted_level"]) >= authority_rank(
            effective_required_level
        ):
            auth_passed = True
            auth_reason = "pinpoint_authority_verified"
            auth_strength = float(winner.get("tunnel_authority_strength", 0.0))
            auth_radius = winner.get("proximity_radius")
        elif tier1_eligible:
            auth_passed = True
            auth_reason = "semantic_tunneling_tier1_verified"
            auth_strength = 0.85
            auth_radius = 2
        else:
            auth_passed = False
            auth_strength = float(winner.get("tunnel_authority_strength", 0.0)) if winner else 0.0
            auth_radius = winner.get("proximity_radius") if winner else None
            if claim_resolution["rejected"]:
                auth_reason = str(claim_resolution["rejected"][0]["reason_code"])
            elif effective_required_level == "user_gate":
                auth_reason = "user_gate_pinpoint_authority_required"
            else:
                auth_reason = "insufficient_authority"

        auth_pillar = {
            "passed": auth_passed,
            "reason_code": auth_reason,
            "spectrum_action": authority_demand.spectrum_action,
            "required_level": effective_required_level,
            "tunnel_tier": authority_demand.tunnel_tier,
            "tunnel_authority_strength": auth_strength,
            "proximity_radius": auth_radius,
            "winner": winner,
            "rejected_claims": claim_resolution["rejected"],
        }

        # --- Pillar 3: Safety / Trust Clearance Port & TunnelValve (fail-closed) ---
        if self._trust_port is None:
            clearance = None
        elif isinstance(self._trust_port, AgentTrustGateAdapter):
            clearance = self._trust_port.get_clearance(
                actor,
                domain,
                clearance_ref=clearance_ref,
                min_trust_score=safety_requirement.min_trust_score,
                ban_threshold=safety_requirement.ban_threshold,
            )
        else:
            clearance = self._trust_port.get_clearance(actor, domain, clearance_ref=clearance_ref)

        if clearance is None:
            safety_pillar: dict[str, Any] = {
                "passed": False,
                "reason_code": "trust_clearance_unavailable",
                "risk_class": safety_requirement.risk_class,
                "min_trust_score": safety_requirement.min_trust_score,
                "trust_score": None,
                "area_restricted": True,
                "valve_state": "tier1_area_restricted",
            }
        else:
            explicit_valve = clearance.valve_state
            derived_valve = explicit_valve or compute_tunnel_valve_state(
                clearance.trust_score,
                min_trust_score=safety_requirement.min_trust_score,
                ban_threshold=safety_requirement.ban_threshold,
            )
            if clearance.area_restricted or derived_valve == "tier1_area_restricted":
                safety_pillar = {
                    "passed": False,
                    "reason_code": "area_restricted" if clearance.area_restricted else "tier1_area_restricted",
                    "risk_class": safety_requirement.risk_class,
                    "min_trust_score": safety_requirement.min_trust_score,
                    "trust_score": clearance.trust_score,
                    "area_restricted": True,
                    "restriction_reason": clearance.restriction_reason,
                    "clearance_ref": clearance.clearance_ref,
                    "valve_state": "tier1_area_restricted",
                }
            elif explicit_valve == "tier2_collapsed_to_review":
                if (
                    tier1_eligible
                    and authority_demand.tunnel_tier == "semantic_tunneling"
                    and safety_requirement.risk_class not in ("high", "high_public_egress")
                ):
                    safety_pillar = {
                        "passed": True,
                        "reason_code": "tier1_open_under_collapsed_tier2_valve",
                        "risk_class": safety_requirement.risk_class,
                        "min_trust_score": safety_requirement.min_trust_score,
                        "trust_score": clearance.trust_score,
                        "area_restricted": False,
                        "clearance_ref": clearance.clearance_ref,
                        "valve_state": "tier2_collapsed_to_review",
                    }
                elif authority_demand.tunnel_tier == "quote_evidence_tunnel":
                    safety_pillar = {
                        "passed": False,
                        "reason_code": "tier2_tunnel_collapsed_to_review",
                        "risk_class": safety_requirement.risk_class,
                        "min_trust_score": safety_requirement.min_trust_score,
                        "trust_score": clearance.trust_score,
                        "area_restricted": False,
                        "clearance_ref": clearance.clearance_ref,
                        "valve_state": "tier2_collapsed_to_review",
                        "requires_second_instance_review": True,
                    }
                else:
                    safety_pillar = {
                        "passed": False,
                        "reason_code": "insufficient_trust_score",
                        "risk_class": safety_requirement.risk_class,
                        "min_trust_score": safety_requirement.min_trust_score,
                        "trust_score": clearance.trust_score,
                        "area_restricted": False,
                        "clearance_ref": clearance.clearance_ref,
                        "valve_state": "tier2_collapsed_to_review",
                    }
            elif clearance.trust_score < safety_requirement.min_trust_score:
                safety_pillar = {
                    "passed": False,
                    "reason_code": "insufficient_trust_score",
                    "risk_class": safety_requirement.risk_class,
                    "min_trust_score": safety_requirement.min_trust_score,
                    "trust_score": clearance.trust_score,
                    "area_restricted": False,
                    "clearance_ref": clearance.clearance_ref,
                    "valve_state": derived_valve,
                }
            elif safety_requirement.requires_two_model_review and not clearance.two_model_review_verified:
                safety_pillar = {
                    "passed": False,
                    "reason_code": "two_model_review_required",
                    "risk_class": safety_requirement.risk_class,
                    "min_trust_score": safety_requirement.min_trust_score,
                    "trust_score": clearance.trust_score,
                    "area_restricted": False,
                    "clearance_ref": clearance.clearance_ref,
                    "valve_state": derived_valve,
                }
            else:
                safety_pillar = {
                    "passed": True,
                    "reason_code": "trust_clearance_verified",
                    "risk_class": safety_requirement.risk_class,
                    "min_trust_score": safety_requirement.min_trust_score,
                    "trust_score": clearance.trust_score,
                    "area_restricted": False,
                    "clearance_ref": clearance.clearance_ref,
                    "valve_state": derived_valve,
                }

        # --- Pillar 4: Direction-Shift Visibility & /disambiguator 4-Stage Coupling ---
        eff_destructive = (
            destructive_or_exposure
            if destructive_or_exposure is not None
            else bool(
                authority_demand.tunnel_tier == "hard_gate"
                or effective_required_level == "user_gate"
                or safety_requirement.risk_class in ("high", "high_public_egress")
            )
        )
        eff_risk_level = (
            "high"
            if safety_requirement.risk_class in ("high", "high_public_egress") or eff_destructive
            else ("medium" if safety_requirement.risk_class == "medium" else "low")
        )
        disambiguation = evaluate_disambiguator_gate(
            missing_target=missing_target,
            destructive_or_exposure=eff_destructive,
            multiple_valid_interpretations=multiple_valid_interpretations,
            risk_level=eff_risk_level,
            ambiguity_level=ambiguity_level,
            direction_shift=direction_shift,
            confirm_direction_shift=confirm_direction_shift,
        )

        failed_pillars = [
            name
            for name, pillar in (
                ("capabilities", cap_pillar),
                ("authority", auth_pillar),
                ("safety", safety_pillar),
            )
            if not pillar["passed"]
        ]
        if not disambiguation["allowed"]:
            failed_pillars.append("disambiguation")

        at_user_gate = effective_required_level == "user_gate"
        escalation = {
            "needed": len(failed_pillars) > 0,
            "escalate_via": "decision-avatar" if (not auth_passed and at_user_gate) else None,
            "ask_where_to_get": (
                ("decision-avatar", "user_gate")
                if (not auth_passed and at_user_gate)
                else (INWARD_FIRST_AUTHORITY_CASCADE if not auth_passed else ())
            ),
        }
        return {
            "schema": THREE_PILLAR_ADMISSION_SCHEMA,
            "allowed": len(failed_pillars) == 0,
            "actor": actor,
            "domain": domain,
            "failed_pillars": failed_pillars,
            "pillars": {
                "capabilities": cap_pillar,
                "authority": auth_pillar,
                "safety": safety_pillar,
            },
            "direction_shift": direction_shift,
            "disambiguation": disambiguation,
            "escalation": escalation,
        }
