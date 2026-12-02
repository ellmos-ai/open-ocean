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
