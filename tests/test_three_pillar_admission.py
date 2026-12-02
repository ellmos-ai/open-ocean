"""TDD tests for B3.1 (T-20261122-370920224): danger-point action classes and ThreePillarAdmissionEvaluator."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


class _FakeTrustPort:
    def __init__(self, clearances: dict[tuple[str, str], object]) -> None:
        self._clearances = clearances

    def get_clearance(self, actor: str, domain: str, *, clearance_ref: str | None = None):
        return self._clearances.get((actor, domain))


class TestDangerPointActionClasses:
    def test_danger_point_classes_registered_and_tier1_unblocked(self) -> None:
        from tools.escalation_ladder import (
            ACTION_MIN_AUTHORITY,
            evaluate_cognitive_action_authority,
            evaluate_escalation,
        )

        # New fine-grained danger-point classes
        assert ACTION_MIN_AUTHORITY["public_branch_push"] == "operator"
        assert ACTION_MIN_AUTHORITY["public_tag_push"] == "user_gate"
        assert ACTION_MIN_AUTHORITY["wip_remote_push"] == "user_gate"
        assert ACTION_MIN_AUTHORITY["data_file_stage"] == "user_gate"
        assert ACTION_MIN_AUTHORITY["destructive_delete"] == "user_gate"

        # Tier 1 local reversible work stays unblocked in semantic_tunneling
        local_edit = evaluate_cognitive_action_authority(
            action_class="branch_commit",
            reversible=True,
            active_goal_or_plan_id="GOAL-W6-N1",
        )
        assert local_edit["allowed"] is True
        assert local_edit["tier"] == "semantic_tunneling"

        # Danger points require hard_gate / user_gate and never slip through Tier 1
        for danger in ("public_tag_push", "wip_remote_push", "data_file_stage", "destructive_delete"):
            blocked = evaluate_cognitive_action_authority(
                action_class=danger,
                reversible=False,
                active_goal_or_plan_id="GOAL-W6-N1",
            )
            assert blocked["allowed"] is False
            assert blocked["tier"] == "hard_gate"
            esc = evaluate_escalation("operator", danger, has_user_gate=False)
            assert esc["allowed"] is False
            assert esc["escalate_to"] == "user_gate"

    def test_ocean_cli_authority_check_enforces_danger_point_and_allows_local(self) -> None:
        cmd_local = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "ocean.py"),
                "authority",
                "check",
                "--action-class",
                "branch_commit",
                "--goal-id",
                "G-1",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert cmd_local.returncode == 0, cmd_local.stderr
        assert json.loads(cmd_local.stdout)["allowed"] is True

        cmd_tag = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "ocean.py"),
                "authority",
                "check",
                "--action-class",
                "public_tag_push",
                "--goal-id",
                "G-1",
                "--json",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert cmd_tag.returncode == 2
        payload = json.loads(cmd_tag.stdout)
        assert payload["allowed"] is False
        assert payload["tier"] == "hard_gate"


class TestThreePillarAdmissionEvaluator:
    def _sample_sources(self) -> dict[str, str]:
        return {
            "DECISIONS.md": (
                "# Decisions\n"
                "Line 2: normal policy\n"
                "D-100: Lukas approved pushing release tag v1.0.0 to public origin.\n"
                "D-099 [superseded]: Old approval for archive tag.\n"
            ),
            "CHAT.log": (
                "User live turn 1: Approve release tag v1.0.0 now.\n"
            ),
        }

    def test_all_three_pillars_pass_with_verified_pinpoint_locator_and_trust_port(self) -> None:
        from tools.escalation_ladder import (
            THREE_PILLAR_ADMISSION_SCHEMA,
            AuthorityClaim,
            AuthorityDemand,
            CapabilityProfile,
            CapabilityRequirements,
            PinpointLocator,
            SafetyRequirement,
            ThreePillarAdmissionEvaluator,
            TrustClearance,
        )

        sources = self._sample_sources()
        locator = PinpointLocator(
            source_id="DECISIONS.md",
            source_hash=_sha256(sources["DECISIONS.md"]),
            line_start=3,
            line_end=3,
            quote="Lukas approved pushing release tag v1.0.0 to public origin.",
            decision_id="D-100",
        )
        claim = AuthorityClaim(
            claim_id="c-100",
            authority_class="explicit_user_decision",
            granted_level="user_gate",
            locators=(locator,),
            effective_time_utc="2026-12-02T05:00:00Z",
        )
        trust_port = _FakeTrustPort(
            {
                ("w6-n1@WORKSTATION-LG", "public-git-ops"): TrustClearance(
                    actor="w6-n1@WORKSTATION-LG",
                    domain="public-git-ops",
                    trust_score=92,
                    area_restricted=False,
                    two_model_review_verified=True,
                    clearance_ref="trust://T-20261122-744680401/w6-n1/public-git-ops",
                )
            }
        )
        evaluator = ThreePillarAdmissionEvaluator(trust_port=trust_port)
        result = evaluator.evaluate(
            actor="w6-n1@WORKSTATION-LG",
            domain="public-git-ops",
            capability_profile=CapabilityProfile(
                strengths=("python", "git_release"),
                weaknesses=("ui-layout-vision",),
                dependencies=("git", "gh", "pre_push_data_gate"),
                quality_score=0.95,
            ),
            capability_requirements=CapabilityRequirements(
                task_class="git_release",
                required_tools=("git", "gh"),
                min_quality=0.9,
            ),
            authority_demand=AuthorityDemand(
                spectrum_action="public_tag_push",
                threshold_level="user_gate",
                tunnel_tier="hard_gate",
            ),
            authority_claims=(claim,),
            source_texts=sources,
            safety_requirement=SafetyRequirement(
                risk_class="high_public_egress",
                min_trust_score=80,
                requires_two_model_review=True,
            ),
        )
        assert result["schema"] == THREE_PILLAR_ADMISSION_SCHEMA
        assert result["allowed"] is True
        assert result["failed_pillars"] == []
        assert result["pillars"]["capabilities"]["passed"] is True
        assert result["pillars"]["authority"]["passed"] is True
        assert result["pillars"]["safety"]["passed"] is True

    def test_rejects_superseded_locator_and_suggests_decision_avatar_at_user_gate(self) -> None:
        from tools.escalation_ladder import (
            AuthorityClaim,
            AuthorityDemand,
            CapabilityProfile,
            CapabilityRequirements,
            PinpointLocator,
            SafetyRequirement,
            ThreePillarAdmissionEvaluator,
            TrustClearance,
        )

        sources = self._sample_sources()
        superseded_locator = PinpointLocator(
            source_id="DECISIONS.md",
            source_hash=_sha256(sources["DECISIONS.md"]),
            line_start=4,
            line_end=4,
            quote="Old approval for archive tag.",
            decision_id="D-099",
        )
        claim = AuthorityClaim(
            claim_id="c-099",
            authority_class="explicit_user_decision",
            granted_level="user_gate",
            locators=(superseded_locator,),
        )
        trust_port = _FakeTrustPort(
            {
                ("agent@HOST", "public-git-ops"): TrustClearance(
                    actor="agent@HOST",
                    domain="public-git-ops",
                    trust_score=90,
                    area_restricted=False,
                    two_model_review_verified=True,
                )
            }
        )
        res = ThreePillarAdmissionEvaluator(trust_port=trust_port).evaluate(
            actor="agent@HOST",
            domain="public-git-ops",
            capability_profile=CapabilityProfile(
                strengths=("git_release",),
                weaknesses=(),
                dependencies=("git",),
                quality_score=0.95,
            ),
            capability_requirements=CapabilityRequirements(task_class="git_release", required_tools=("git",)),
            authority_demand=AuthorityDemand(
                spectrum_action="public_tag_push",
                threshold_level="user_gate",
                tunnel_tier="hard_gate",
            ),
            authority_claims=(claim,),
            source_texts=sources,
            superseded_ids=("D-099",),
            safety_requirement=SafetyRequirement(risk_class="high", min_trust_score=80),
        )
        assert res["allowed"] is False
        assert "authority" in res["failed_pillars"]
        assert res["escalation"]["escalate_via"] == "decision-avatar"
        assert "user_gate" in res["escalation"]["ask_where_to_get"]

    def test_authority_hierarchy_prefers_live_user_word_over_policy_and_hypothesis(self) -> None:
        from tools.escalation_ladder import (
            AuthorityClaim,
            PinpointLocator,
            resolve_authority_claims,
        )

        sources = self._sample_sources()
        c_hyp = AuthorityClaim(
            claim_id="hyp",
            authority_class="user_mind_hypothesis",
            granted_level="operator",
            locators=(
                PinpointLocator(
                    source_id="DECISIONS.md",
                    source_hash=_sha256(sources["DECISIONS.md"]),
                    line_start=2,
                    line_end=2,
                    quote="normal policy",
                ),
            ),
            effective_time_utc="2026-12-02T06:00:00Z",
        )
        c_live = AuthorityClaim(
            claim_id="live",
            authority_class="live_user_word",
            granted_level="user_gate",
            locators=(
                PinpointLocator(
                    source_id="CHAT.log",
                    source_hash=_sha256(sources["CHAT.log"]),
                    line_start=1,
                    line_end=1,
                    quote="Approve release tag v1.0.0 now.",
                ),
            ),
            effective_time_utc="2026-12-02T05:00:00Z",
        )
        resolved = resolve_authority_claims([c_hyp, c_live], source_texts=sources)
        assert resolved["winner"]["claim_id"] == "live"
        assert resolved["winner"]["authority_class"] == "live_user_word"

    def test_fail_closed_on_area_restricted_low_trust_or_missing_trust_port(self) -> None:
        from tools.escalation_ladder import (
            AuthorityDemand,
            CapabilityProfile,
            CapabilityRequirements,
            SafetyRequirement,
            ThreePillarAdmissionEvaluator,
            TrustClearance,
        )

        # Area restricted -> fail-closed
        restricted_port = _FakeTrustPort(
            {
                ("agent@HOST", "public-git-ops"): TrustClearance(
                    actor="agent@HOST",
                    domain="public-git-ops",
                    trust_score=95,
                    area_restricted=True,
                    restriction_reason="recent_data_leak",
                )
            }
        )
        res_restricted = ThreePillarAdmissionEvaluator(trust_port=restricted_port).evaluate(
            actor="agent@HOST",
            domain="public-git-ops",
            capability_profile=CapabilityProfile(strengths=("git",), weaknesses=(), dependencies=("git",), quality_score=0.9),
            capability_requirements=CapabilityRequirements(task_class="git", required_tools=("git",)),
            authority_demand=AuthorityDemand(spectrum_action="branch_commit", threshold_level="worker"),
            active_goal_or_plan_id="GOAL-1",
            safety_requirement=SafetyRequirement(risk_class="medium", min_trust_score=50),
        )
        assert res_restricted["allowed"] is False
        assert res_restricted["failed_pillars"] == ["safety"]
        assert res_restricted["pillars"]["safety"]["reason_code"] == "area_restricted"

        # Trust below threshold -> fail-closed
        low_port = _FakeTrustPort(
            {
                ("agent@HOST", "public-git-ops"): TrustClearance(
                    actor="agent@HOST",
                    domain="public-git-ops",
                    trust_score=40,
                    area_restricted=False,
                )
            }
        )
        res_low = ThreePillarAdmissionEvaluator(trust_port=low_port).evaluate(
            actor="agent@HOST",
            domain="public-git-ops",
            capability_profile=CapabilityProfile(strengths=("git",), weaknesses=(), dependencies=("git",), quality_score=0.9),
            capability_requirements=CapabilityRequirements(task_class="git", required_tools=("git",)),
            authority_demand=AuthorityDemand(spectrum_action="branch_commit", threshold_level="worker"),
            active_goal_or_plan_id="GOAL-1",
            safety_requirement=SafetyRequirement(risk_class="high", min_trust_score=80),
        )
        assert res_low["allowed"] is False
        assert res_low["pillars"]["safety"]["reason_code"] == "insufficient_trust_score"

        # Missing trust port -> fail-closed
        res_missing = ThreePillarAdmissionEvaluator(trust_port=None).evaluate(
            actor="agent@HOST",
            domain="public-git-ops",
            capability_profile=CapabilityProfile(strengths=("git",), weaknesses=(), dependencies=("git",), quality_score=0.9),
            capability_requirements=CapabilityRequirements(task_class="git", required_tools=("git",)),
            authority_demand=AuthorityDemand(spectrum_action="branch_commit", threshold_level="worker"),
            active_goal_or_plan_id="GOAL-1",
            safety_requirement=SafetyRequirement(risk_class="high", min_trust_score=80),
        )
        assert res_missing["allowed"] is False
        assert res_missing["pillars"]["safety"]["reason_code"] == "trust_clearance_unavailable"

    def test_capability_pillar_blocks_weakness_and_missing_dependencies(self) -> None:
        from tools.escalation_ladder import (
            AuthorityDemand,
            CapabilityProfile,
            CapabilityRequirements,
            SafetyRequirement,
            ThreePillarAdmissionEvaluator,
            TrustClearance,
        )

        port = _FakeTrustPort(
            {
                ("agent@HOST", "ui-design"): TrustClearance(
                    actor="agent@HOST",
                    domain="ui-design",
                    trust_score=90,
                    area_restricted=False,
                )
            }
        )
        res = ThreePillarAdmissionEvaluator(trust_port=port).evaluate(
            actor="agent@HOST",
            domain="ui-design",
            capability_profile=CapabilityProfile(
                strengths=("python",),
                weaknesses=("ui-layout-vision",),
                dependencies=("python",),
                quality_score=0.85,
            ),
            capability_requirements=CapabilityRequirements(
                task_class="ui-layout-vision",
                required_tools=("python", "playwright"),
                min_quality=0.8,
            ),
            authority_demand=AuthorityDemand(spectrum_action="task_execute", threshold_level="worker"),
            active_goal_or_plan_id="GOAL-UI",
            safety_requirement=SafetyRequirement(risk_class="low", min_trust_score=50),
        )
        assert res["allowed"] is False
        assert "capabilities" in res["failed_pillars"]
        assert "playwright" in res["pillars"]["capabilities"]["missing_dependencies"]
        assert "ui-layout-vision" in res["pillars"]["capabilities"]["matched_weaknesses"]

    def test_agent_trust_gate_adapter_and_tunnel_valve_tiers_1_2_3(self) -> None:
        from tools.escalation_ladder import (
            AgentTrustGateAdapter,
            AuthorityClaim,
            AuthorityDemand,
            CapabilityProfile,
            CapabilityRequirements,
            PinpointLocator,
            SafetyRequirement,
            ThreePillarAdmissionEvaluator,
        )

        sources = self._sample_sources()
        # Adapter using stdlib score map + callback (no third-party package required, INV-LOCAL-01)
        adapter = AgentTrustGateAdapter(
            scores={
                ("worker@HOST", "local-repo"): 45,  # degraded: ban=20 < 45 < min=60 -> tier2_collapsed_to_review
                ("worker@HOST", "banned-domain"): 15,  # <= ban=20 -> tier1_area_restricted
                ("worker@HOST", "clean-domain"): 85,  # >= 60 -> open
                ("star@HOST", "public-git-ops"): 100,  # perfect trust -> still never bypasses Tier 3 hard_gate
            },
            default_min_trust_score=60,
            default_ban_threshold=20,
        )
        evaluator = ThreePillarAdmissionEvaluator(trust_port=adapter)
        cap_profile = CapabilityProfile(
            strengths=("python", "git", "git_release"),
            weaknesses=(),
            dependencies=("git", "gh"),
            quality_score=0.95,
        )

        # 1) Degraded trust (45): Tier 1 semantic_tunneling in local worktree STAYS OPEN
        res_t1 = evaluator.evaluate(
            actor="worker@HOST",
            domain="local-repo",
            capability_profile=cap_profile,
            capability_requirements=CapabilityRequirements(task_class="git", required_tools=("git",)),
            authority_demand=AuthorityDemand(
                spectrum_action="branch_commit",
                threshold_level="worker",
                tunnel_tier="semantic_tunneling",
            ),
            active_goal_or_plan_id="GOAL-LOCAL",
            safety_requirement=SafetyRequirement(risk_class="standard", min_trust_score=60),
        )
        assert res_t1["allowed"] is True
        assert res_t1["pillars"]["safety"]["valve_state"] == "tier2_collapsed_to_review"
        assert res_t1["pillars"]["authority"]["passed"] is True

        # 2) Degraded trust (45): Tier 2 quote_evidence_tunnel COLLAPSES to second-instance/operator review
        op_claim = AuthorityClaim(
            claim_id="c-op",
            authority_class="decision_ledger",
            granted_level="operator",
            locators=(
                PinpointLocator(
                    source_id="DECISIONS.md",
                    source_hash=_sha256(sources["DECISIONS.md"]),
                    line_start=2,
                    line_end=2,
                    quote="normal policy",
                ),
            ),
            effective_time_utc="2026-12-02T09:00:00Z",
        )
        res_t2 = evaluator.evaluate(
            actor="worker@HOST",
            domain="local-repo",
            capability_profile=cap_profile,
            capability_requirements=CapabilityRequirements(task_class="git", required_tools=("git",)),
            authority_demand=AuthorityDemand(
                spectrum_action="public_branch_push",
                threshold_level="operator",
                tunnel_tier="quote_evidence_tunnel",
            ),
            authority_claims=(op_claim,),
            source_texts=sources,
            safety_requirement=SafetyRequirement(risk_class="standard", min_trust_score=60),
        )
        assert res_t2["allowed"] is False
        assert "safety" in res_t2["failed_pillars"]
        assert res_t2["pillars"]["safety"]["valve_state"] == "tier2_collapsed_to_review"
        assert res_t2["pillars"]["safety"]["reason_code"] == "tier2_tunnel_collapsed_to_review"

        # 3) Banned trust (15 <= 20): even Tier 1 is blocked in banned-domain, clean-domain stays free
        res_ban = evaluator.evaluate(
            actor="worker@HOST",
            domain="banned-domain",
            capability_profile=cap_profile,
            capability_requirements=CapabilityRequirements(task_class="git", required_tools=("git",)),
            authority_demand=AuthorityDemand(
                spectrum_action="branch_commit",
                threshold_level="worker",
                tunnel_tier="semantic_tunneling",
            ),
            active_goal_or_plan_id="GOAL-LOCAL",
            safety_requirement=SafetyRequirement(risk_class="standard", min_trust_score=60),
        )
        assert res_ban["allowed"] is False
        assert "safety" in res_ban["failed_pillars"]
        assert res_ban["pillars"]["safety"]["valve_state"] == "tier1_area_restricted"

        res_clean = evaluator.evaluate(
            actor="worker@HOST",
            domain="clean-domain",
            capability_profile=cap_profile,
            capability_requirements=CapabilityRequirements(task_class="git", required_tools=("git",)),
            authority_demand=AuthorityDemand(
                spectrum_action="branch_commit",
                threshold_level="worker",
                tunnel_tier="semantic_tunneling",
            ),
            active_goal_or_plan_id="GOAL-LOCAL",
            safety_requirement=SafetyRequirement(risk_class="standard", min_trust_score=60),
        )
        assert res_clean["allowed"] is True
        assert res_clean["pillars"]["safety"]["valve_state"] == "open"

        # 4) Trust 100 + decision_avatar claiming user_gate NEVER bypasses Tier 3 hard_gate
        avatar_claim = AuthorityClaim(
            claim_id="c-av",
            authority_class="decision_avatar",
            granted_level="user_gate",
            locators=(
                PinpointLocator(
                    source_id="DECISIONS.md",
                    source_hash=_sha256(sources["DECISIONS.md"]),
                    line_start=2,
                    line_end=2,
                    quote="normal policy",
                ),
            ),
            effective_time_utc="2026-12-02T09:50:00Z",
        )
        res_t3 = evaluator.evaluate(
            actor="star@HOST",
            domain="public-git-ops",
            capability_profile=cap_profile,
            capability_requirements=CapabilityRequirements(task_class="git_release", required_tools=("git", "gh")),
            authority_demand=AuthorityDemand(
                spectrum_action="public_tag_push",
                threshold_level="user_gate",
                tunnel_tier="hard_gate",
            ),
            authority_claims=(avatar_claim,),
            source_texts=sources,
            safety_requirement=SafetyRequirement(risk_class="high_public_egress", min_trust_score=80),
        )
        assert res_t3["allowed"] is False
        assert "authority" in res_t3["failed_pillars"]

        # 5) Callback / duck-typed ledger mode in AgentTrustGateAdapter
        cb_adapter = AgentTrustGateAdapter(
            ledger_fn=lambda actor, domain: {"score": 78, "two_model_review_verified": True}
            if actor == "cb@HOST"
            else None
        )
        clearance = cb_adapter.get_clearance("cb@HOST", "local-repo")
        assert clearance is not None
        assert clearance.trust_score == 78
        assert clearance.valve_state == "open"
        assert clearance.two_model_review_verified is True

    def test_proximity_time_decay_direction_shift_and_disambiguator_stages_a_b_c_d(self) -> None:
        from tools.escalation_ladder import (
            AgentTrustGateAdapter,
            AuthorityClaim,
            AuthorityDemand,
            CapabilityProfile,
            CapabilityRequirements,
            PinpointLocator,
            SafetyRequirement,
            ThreePillarAdmissionEvaluator,
            evaluate_disambiguator_gate,
            resolve_authority_claims,
            tunnel_authority_strength,
        )

        sources = self._sample_sources()
        ref_time = "2026-12-02T10:00:00Z"

        c_live = AuthorityClaim(
            claim_id="c-live",
            authority_class="live_user_word",
            granted_level="user_gate",
            locators=(
                PinpointLocator(
                    source_id="CHAT.log",
                    source_hash=_sha256(sources["CHAT.log"]),
                    line_start=1,
                    line_end=1,
                    quote="Approve release tag v1.0.0 now.",
                ),
            ),
            effective_time_utc="2026-12-02T09:55:00Z",
            direction_tag="public_release",
        )
        c_recent = AuthorityClaim(
            claim_id="c-recent",
            authority_class="recent_user_session",
            granted_level="operator",
            locators=(
                PinpointLocator(
                    source_id="DECISIONS.md",
                    source_hash=_sha256(sources["DECISIONS.md"]),
                    line_start=2,
                    line_end=2,
                    quote="normal policy",
                ),
            ),
            effective_time_utc="2026-12-02T09:50:00Z",
        )
        c_ledger_today = AuthorityClaim(
            claim_id="c-ledger-today",
            authority_class="decision_ledger",
            granted_level="user_gate",
            locators=(
                PinpointLocator(
                    source_id="DECISIONS.md",
                    source_hash=_sha256(sources["DECISIONS.md"]),
                    line_start=3,
                    line_end=3,
                    quote="Lukas approved pushing release tag v1.0.0 to public origin.",
                    decision_id="D-100",
                ),
            ),
            effective_time_utc="2026-12-02T09:55:00Z",
        )
        c_ledger_90d = AuthorityClaim(
            claim_id="c-ledger-90d",
            authority_class="decision_ledger",
            granted_level="user_gate",
            locators=(
                PinpointLocator(
                    source_id="DECISIONS.md",
                    source_hash=_sha256(sources["DECISIONS.md"]),
                    line_start=2,
                    line_end=2,
                    quote="normal policy",
                ),
            ),
            effective_time_utc="2026-09-03T10:00:00Z",
            forbids_action=True,
            direction_tag="local_only",
        )
        c_superseded = AuthorityClaim(
            claim_id="c-sup",
            authority_class="decision_ledger",
            granted_level="user_gate",
            effective_time_utc="2026-12-02T09:55:00Z",
            superseded=True,
        )
        c_mind = AuthorityClaim(
            claim_id="c-mind",
            authority_class="user_mind_hypothesis",
            granted_level="operator",
            locators=(
                PinpointLocator(
                    source_id="DECISIONS.md",
                    source_hash=_sha256(sources["DECISIONS.md"]),
                    line_start=2,
                    line_end=2,
                    quote="normal policy",
                ),
            ),
            effective_time_utc="2026-12-02T09:55:00Z",
            direction_tag="local_only",
        )
        c_model = AuthorityClaim(
            claim_id="c-model",
            authority_class="model_inference",
            granted_level="worker",
            effective_time_utc="2026-12-02T09:55:00Z",
        )

        # Proximity + time-decay monotonicity
        s_live = tunnel_authority_strength(c_live, reference_time_utc=ref_time)
        s_recent = tunnel_authority_strength(c_recent, reference_time_utc=ref_time)
        s_ledger_today = tunnel_authority_strength(c_ledger_today, reference_time_utc=ref_time)
        s_ledger_90d = tunnel_authority_strength(c_ledger_90d, reference_time_utc=ref_time)
        s_sup = tunnel_authority_strength(c_superseded, reference_time_utc=ref_time)
        s_mind = tunnel_authority_strength(c_mind, reference_time_utc=ref_time)
        s_model = tunnel_authority_strength(c_model, reference_time_utc=ref_time)

        assert s_live == 1.0
        assert s_recent == 0.85
        assert s_ledger_today == 0.7
        assert 0.0 < s_ledger_90d < s_ledger_today
        assert s_sup == 0.0
        assert s_mind == 0.5
        assert s_model == 0.15

        resolved = resolve_authority_claims(
            [c_ledger_90d, c_mind, c_live],
            source_texts=sources,
            reference_time_utc=ref_time,
            avatar_expected_direction="local_only",
        )
        assert resolved["winner"]["claim_id"] == "c-live"
        assert resolved["winner"]["proximity_radius"] == 1
        assert resolved["winner"]["tunnel_authority_strength"] == 1.0
        assert resolved["direction_shift"]["detected"] is True
        assert resolved["direction_shift"]["deviates_from_avatar"] is True
        assert resolved["direction_shift"]["age_days_gap"] >= 89.0

        # Direct /disambiguator 4-stage matrix + Overconfidence-Guard checks
        st_a = evaluate_disambiguator_gate(risk_level="low", ambiguity_level="low")
        assert st_a["stage"] == "A" and st_a["allowed"] is True
        st_b = evaluate_disambiguator_gate(
            missing_target=True,
            destructive_or_exposure=False,
            multiple_valid_interpretations=True,
            risk_level="low",
        )
        assert st_b["overconfidence_guard_triggered"] is True
        assert st_b["stage"] == "B" and st_b["allowed"] is True
        st_c = evaluate_disambiguator_gate(
            destructive_or_exposure=True,
            risk_level="high",
            direction_shift=resolved["direction_shift"],
            confirm_direction_shift=False,
        )
        assert st_c["stage"] == "C"
        assert st_c["allowed"] is False
        assert st_c["reason_code"] == "direction_shift_confirmation_required"
        st_d = evaluate_disambiguator_gate(
            missing_target=True,
            destructive_or_exposure=True,
            multiple_valid_interpretations=True,
            risk_level="high",
            ambiguity_level="high",
        )
        assert st_d["stage"] == "D"
        assert st_d["allowed"] is False
        assert st_d["reason_code"] == "clarification_dialogue_required"

        # Integrated ThreePillarAdmissionEvaluator Stage C pause -> confirm_direction_shift=True -> pass
        adapter = AgentTrustGateAdapter(
            scores={("rel@HOST", "public-git-ops"): 92},
            two_model_review_verified=True,
        )
        evaluator = ThreePillarAdmissionEvaluator(trust_port=adapter)
        cap_profile = CapabilityProfile(
            strengths=("git_release",),
            weaknesses=(),
            dependencies=("git", "gh"),
            quality_score=0.96,
        )
        paused = evaluator.evaluate(
            actor="rel@HOST",
            domain="public-git-ops",
            capability_profile=cap_profile,
            capability_requirements=CapabilityRequirements(task_class="git_release", required_tools=("git", "gh")),
            authority_demand=AuthorityDemand(
                spectrum_action="public_tag_push",
                threshold_level="user_gate",
                tunnel_tier="hard_gate",
            ),
            authority_claims=(c_ledger_90d, c_mind, c_live),
            source_texts=sources,
            safety_requirement=SafetyRequirement(
                risk_class="high_public_egress",
                min_trust_score=80,
                requires_two_model_review=True,
            ),
            reference_time_utc=ref_time,
            avatar_expected_direction="local_only",
            confirm_direction_shift=False,
        )
        assert paused["allowed"] is False
        assert "disambiguation" in paused["failed_pillars"]
        assert paused["disambiguation"]["stage"] == "C"
        assert paused["disambiguation"]["reason_code"] == "direction_shift_confirmation_required"
        assert paused["direction_shift"]["detected"] is True
        assert paused["direction_shift"]["deviates_from_avatar"] is True

        confirmed = evaluator.evaluate(
            actor="rel@HOST",
            domain="public-git-ops",
            capability_profile=cap_profile,
            capability_requirements=CapabilityRequirements(task_class="git_release", required_tools=("git", "gh")),
            authority_demand=AuthorityDemand(
                spectrum_action="public_tag_push",
                threshold_level="user_gate",
                tunnel_tier="hard_gate",
            ),
            authority_claims=(c_ledger_90d, c_mind, c_live),
            source_texts=sources,
            safety_requirement=SafetyRequirement(
                risk_class="high_public_egress",
                min_trust_score=80,
                requires_two_model_review=True,
            ),
            reference_time_utc=ref_time,
            avatar_expected_direction="local_only",
            confirm_direction_shift=True,
        )
        assert confirmed["allowed"] is True
        assert confirmed["direction_shift"]["detected"] is True
        assert confirmed["pillars"]["authority"]["tunnel_authority_strength"] == 1.0

    def test_inward_first_cascade_returned_when_non_user_gate_authority_missing(self) -> None:
        from tools.escalation_ladder import (
            INWARD_FIRST_AUTHORITY_CASCADE,
            AgentTrustGateAdapter,
            AuthorityDemand,
            CapabilityProfile,
            CapabilityRequirements,
            SafetyRequirement,
            ThreePillarAdmissionEvaluator,
        )

        adapter = AgentTrustGateAdapter(scores={("op@HOST", "local-repo"): 85})
        res = ThreePillarAdmissionEvaluator(trust_port=adapter).evaluate(
            actor="op@HOST",
            domain="local-repo",
            capability_profile=CapabilityProfile(
                strengths=("git",),
                weaknesses=(),
                dependencies=("git",),
                quality_score=0.9,
            ),
            capability_requirements=CapabilityRequirements(task_class="git", required_tools=("git",)),
            authority_demand=AuthorityDemand(
                spectrum_action="protected_branch_merge",
                threshold_level="operator",
                tunnel_tier="quote_evidence_tunnel",
            ),
            safety_requirement=SafetyRequirement(risk_class="standard", min_trust_score=60),
        )
        assert res["allowed"] is False
        assert "authority" in res["failed_pillars"]
        assert tuple(res["escalation"]["ask_where_to_get"]) == INWARD_FIRST_AUTHORITY_CASCADE
        assert tuple(res["escalation"]["ask_where_to_get"]) == (
            "context_tunnel_and_goal",
            "decisions_and_user_mind",
            "parent_orchestrator",
            "user_gate",
        )

    def test_adapter_events_stdlib_fallback_and_evaluator_stage_b_and_d(self) -> None:
        from tools.escalation_ladder import (
            AgentTrustGateAdapter,
            AuthorityClaim,
            AuthorityDemand,
            CapabilityProfile,
            CapabilityRequirements,
            PinpointLocator,
            SafetyRequirement,
            ThreePillarAdmissionEvaluator,
        )

        raw_log = "2026-12-01: Clean verified build on local-repo.\n"
        sources = self._sample_sources()
        sources["LOG.txt"] = raw_log
        valid_hash = hashlib.sha256(raw_log.encode("utf-8")).hexdigest()

        # Pure stdlib trust_events evaluation (valid quote -> open; tampered quote -> fail-closed restricted)
        ok_adapter = AgentTrustGateAdapter(
            trust_events=[
                {
                    "agent_id": "a@HOST",
                    "domain": "local-repo",
                    "delta": +20,
                    "evidence": {
                        "source_id": "LOG.txt",
                        "quote": "Clean verified build on local-repo.",
                        "source_hash": valid_hash,
                    },
                }
            ],
            source_resolver=lambda sid: sources.get(sid, ""),
            default_min_trust_score=60,
        )
        ok_cl = ok_adapter.get_clearance("a@HOST", "local-repo")
        assert ok_cl is not None
        assert ok_cl.trust_score == 70
        assert ok_cl.valve_state == "open"

        bad_adapter = AgentTrustGateAdapter(
            trust_events=[
                {
                    "agent_id": "a@HOST",
                    "domain": "local-repo",
                    "delta": +40,
                    "evidence": {
                        "source_id": "LOG.txt",
                        "quote": "Fabricated praise not in log",
                        "source_hash": valid_hash,
                    },
                }
            ],
            source_resolver=lambda sid: sources.get(sid, ""),
        )
        bad_cl = bad_adapter.get_clearance("a@HOST", "local-repo")
        assert bad_cl is not None
        assert bad_cl.area_restricted is True
        assert bad_cl.valve_state == "tier1_area_restricted"

        evaluator = ThreePillarAdmissionEvaluator(trust_port=ok_adapter)
        cap_profile = CapabilityProfile(
            strengths=("git",),
            weaknesses=(),
            dependencies=("git",),
            quality_score=0.95,
        )

        # Low-risk direction shift -> Stage B allowed with visible contradiction_notice
        c_old = AuthorityClaim(
            claim_id="c-old",
            authority_class="decision_ledger",
            granted_level="worker",
            locators=(
                PinpointLocator(
                    source_id="DECISIONS.md",
                    source_hash=_sha256(sources["DECISIONS.md"]),
                    line_start=2,
                    line_end=2,
                    quote="normal policy",
                ),
            ),
            effective_time_utc="2026-09-01T10:00:00Z",
            direction_tag="draft_only",
        )
        c_live = AuthorityClaim(
            claim_id="c-live",
            authority_class="live_user_word",
            granted_level="operator",
            locators=(
                PinpointLocator(
                    source_id="CHAT.log",
                    source_hash=_sha256(sources["CHAT.log"]),
                    line_start=1,
                    line_end=1,
                    quote="Approve release tag v1.0.0 now.",
                ),
            ),
            effective_time_utc="2026-12-02T09:58:00Z",
            direction_tag="feature_commit",
        )
        res_b = evaluator.evaluate(
            actor="a@HOST",
            domain="local-repo",
            capability_profile=cap_profile,
            capability_requirements=CapabilityRequirements(task_class="git", required_tools=("git",)),
            authority_demand=AuthorityDemand(
                spectrum_action="branch_commit",
                threshold_level="worker",
                tunnel_tier="quote_evidence_tunnel",
            ),
            authority_claims=(c_old, c_live),
            source_texts=sources,
            safety_requirement=SafetyRequirement(risk_class="low", min_trust_score=60),
            reference_time_utc="2026-12-02T10:00:00Z",
        )
        assert res_b["allowed"] is True
        assert res_b["disambiguation"]["stage"] == "B"
        assert res_b["disambiguation"]["contradiction_notice"]

        # High ambiguity + high risk -> Stage D clarification_dialogue_required
        res_d = evaluator.evaluate(
            actor="a@HOST",
            domain="local-repo",
            capability_profile=cap_profile,
            capability_requirements=CapabilityRequirements(task_class="git", required_tools=("git",)),
            authority_demand=AuthorityDemand(
                spectrum_action="public_branch_push",
                threshold_level="operator",
                tunnel_tier="quote_evidence_tunnel",
            ),
            authority_claims=(c_live,),
            source_texts=sources,
            safety_requirement=SafetyRequirement(risk_class="high", min_trust_score=60),
            missing_target=True,
            multiple_valid_interpretations=True,
            ambiguity_level="high",
        )
        assert res_d["allowed"] is False
        assert "disambiguation" in res_d["failed_pillars"]
        assert res_d["disambiguation"]["stage"] == "D"
        assert res_d["disambiguation"]["reason_code"] == "clarification_dialogue_required"
