"""End-to-end weekend escape room ranking pipeline orchestrating all 7 domain subpackages."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from escape_room_rank.carpool_gap_urgency import (
    CarpoolGapUrgencyService,
    CarpoolRuleCandidate,
    CarpoolSessionSnapshot,
)
from escape_room_rank.core import EscapeRankError, ReasonCode
from escape_room_rank.escape_rank_registry import (
    EscapeRankRegistryService,
    PolicyEdition,
    PolicyPatchRequest,
)
from escape_room_rank.escape_rerank_trace import AblationDelta, EscapeRerankTraceService
from escape_room_rank.final_board import run_final_board_scenario
from escape_room_rank.gm_slot_quota import (
    BranchDemand,
    GmSlotQuotaService,
    SessionQuotaCandidate,
)
from escape_room_rank.repeat_play_penalizer import (
    ChannelSignalCandidate,
    RepeatPlayPenalizerService,
)
from escape_room_rank.room_thrill_scorer import (
    EscapeRoomCandidate,
    PlayerProfile,
    RoomThrillScorerService,
)
from escape_room_rank.theme_sliding_spread import (
    ThemeCandidate,
    ThemeSlidingSpreadService,
)


def parse_player_profile(raw: dict[str, Any]) -> PlayerProfile:
    """Parse raw dictionary into immutable PlayerProfile contract."""
    return PlayerProfile(
        player_id=str(raw["player_id"]),
        party_size=int(raw["party_size"]),
        horror_tolerance=float(raw["horror_tolerance"]),
        preferred_puzzle_density=float(raw["preferred_puzzle_density"]),
        preferred_themes=tuple(str(t) for t in (raw.get("preferred_themes") or ())),
        recent_played_rooms=tuple(str(r) for r in (raw.get("recent_played_rooms") or ())),
        preferred_branch=str(raw.get("preferred_branch") or ""),
    )


def parse_candidate_list(raw_items: list[dict[str, Any]]) -> list[EscapeRoomCandidate]:
    """Parse raw JSON dictionaries into EscapeRoomCandidate objects."""
    parsed: list[EscapeRoomCandidate] = []
    for item in raw_items:
        raw_logit = item.get("raw_recall_logit")
        parsed.append(
            EscapeRoomCandidate(
                session_id=str(item["session_id"]),
                room_id=str(item["room_id"]),
                title=str(item.get("title") or item["room_id"]),
                theme=str(item["theme"]),
                branch_id=str(item["branch_id"]),
                gm_id=str(item["gm_id"]),
                horror_level=float(item["horror_level"]),
                puzzle_density=float(item["puzzle_density"]),
                min_party=int(item["min_party"]),
                max_party=int(item["max_party"]),
                duration_minutes=int(item["duration_minutes"]),
                current_players=int(item["current_players"]),
                open_ts=int(item["open_ts"]),
                kickoff_ts=int(item["kickoff_ts"]),
                base_rating=float(item.get("base_rating", 4.5)),
                raw_recall_logit=float(raw_logit) if raw_logit is not None else None,
                display_position=int(item.get("display_position", 1)),
                historical_ctr=float(item.get("historical_ctr", 0.12)),
                exposure_count_24h=int(item.get("exposure_count_24h", 0)),
                hours_since_last_exposure=float(item.get("hours_since_last_exposure", 24.0)),
                is_maintenance=bool(item.get("is_maintenance", False)),
                has_gm_assigned=bool(item.get("has_gm_assigned", True)),
                is_vip_locked=bool(item.get("is_vip_locked", False)),
                is_early_bird=bool(item.get("is_early_bird", False)),
                relevance_label=int(item.get("relevance_label", 0)),
                tags=tuple(str(t) for t in (item.get("tags") or ())),
            )
        )
    return parsed


def _build_rules_for_candidate(cand: EscapeRoomCandidate) -> tuple[CarpoolRuleCandidate, ...]:
    rules: list[CarpoolRuleCandidate] = []
    if cand.is_maintenance:
        rules.append(CarpoolRuleCandidate(rule_id="maint", rule_kind="MAINTENANCE_LOCK", blocks_booking=True))
    if not cand.has_gm_assigned:
        rules.append(CarpoolRuleCandidate(rule_id="nogm", rule_kind="NO_GM_HOLD", blocks_booking=True))
    if cand.is_vip_locked:
        rules.append(CarpoolRuleCandidate(rule_id="vip", rule_kind="VIP_LOCKOUT", blocks_booking=True))
    if cand.is_early_bird:
        rules.append(CarpoolRuleCandidate(rule_id="early", rule_kind="EARLY_BIRD_BONUS", boost_delta=0.45))
    return tuple(rules)


class EscapeRankPipeline:
    """Coordinates policy propagation, scoring, urgency, debiasing, spread, quota, and trace audit."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
    ) -> None:
        seed_cfg: dict[str, Any] | None = None
        if policy_path and Path(policy_path).is_file():
            seed_cfg = json.loads(Path(policy_path).read_text(encoding="utf-8"))

        self.registry = EscapeRankRegistryService(db_path=db_path, seed_config=seed_cfg)
        self.trace_vault = EscapeRerankTraceService(db_path=db_path)

        edition = self.registry.current_edition()
        self.thrill_scorer = RoomThrillScorerService(
            temperature=edition.thrill_temperature,
            ood_distance_threshold=edition.ood_distance_threshold,
            ood_energy_threshold=edition.ood_energy_threshold,
            theme_weights=edition.theme_weights,
        )
        self.carpool_urgency = CarpoolGapUrgencyService(
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            needs_one_boost=edition.carpool_needs_one_boost,
            urgent_minutes=edition.carpool_urgent_minutes,
        )
        self.theme_spread = ThemeSlidingSpreadService(
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            spread_window=edition.theme_spread_window,
            mmr_lambda=edition.mmr_lambda,
            top_k=edition.top_k,
        )
        self.gm_quota = GmSlotQuotaService(
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            branch_budgets=edition.branch_slot_budgets,
        )
        self.fatigue_penalizer = RepeatPlayPenalizerService(
            half_life_hours=edition.fatigue_half_life_hours,
            ips_clip_min=edition.ips_clip_min,
        )

    def sync_active_policy(self) -> tuple[PolicyEdition, tuple[str, ...]]:
        """Propagate active (edition_id, config_hash) to all stateful downstream services."""
        edition = self.registry.current_edition()
        invalidated: list[str] = []

        self.thrill_scorer.temperature = edition.thrill_temperature
        self.thrill_scorer.ood_distance_threshold = edition.ood_distance_threshold
        self.thrill_scorer.ood_energy_threshold = edition.ood_energy_threshold
        self.thrill_scorer.theme_weights = dict(edition.theme_weights)
        self.fatigue_penalizer.update_params(edition.fatigue_half_life_hours, edition.ips_clip_min)

        if self.carpool_urgency.sync_policy(
            edition.edition_id,
            edition.config_hash,
            edition.carpool_needs_one_boost,
            edition.carpool_urgent_minutes,
        ):
            invalidated.append("carpool_gap_urgency")

        if self.theme_spread.sync_policy(
            edition.edition_id,
            edition.config_hash,
            edition.theme_spread_window,
            edition.mmr_lambda,
            edition.top_k,
        ):
            invalidated.append("theme_sliding_spread")

        if self.gm_quota.sync_policy(
            edition.edition_id,
            edition.config_hash,
            edition.branch_slot_budgets,
        ):
            invalidated.append("gm_slot_quota")

        return edition, tuple(invalidated)

    def publish_policy(self, patch: PolicyPatchRequest) -> dict[str, Any]:
        """Publish a new policy edition and immediately invalidate downstream module caches."""
        receipt = self.registry.publish_update(patch)
        _, invalidated = self.sync_active_policy()
        return {
            "receipt": receipt.to_dict(),
            "synchronized_invalidations": list(invalidated),
        }

    def rollback_policy(self, target_edition_id: str, timestamp: int = 1733400600) -> dict[str, Any]:
        """Roll back active policy edition and invalidate downstream caches."""
        receipt = self.registry.rollback(target_edition_id, timestamp=timestamp)
        _, invalidated = self.sync_active_policy()
        return {
            "receipt": receipt.to_dict(),
            "synchronized_invalidations": list(invalidated),
        }

    def rank_weekend_sessions(
        self,
        *,
        request_id: str,
        player: PlayerProfile,
        candidates: list[EscapeRoomCandidate],
        query_ts: int,
        total_slots: int | None = None,
        top_k: int | None = None,
    ) -> dict[str, Any]:
        """Execute full 6-stage ranking pipeline and persist audit trace."""
        edition, invalidated = self.sync_active_policy()
        k = top_k if top_k is not None else edition.top_k

        thrill_report = self.thrill_scorer.score_candidates(player, candidates)
        thrill_map = self.thrill_scorer.by_session(thrill_report)

        reason_hist: dict[str, int] = {}
        carpool_map = {}
        bookable_cands: list[EscapeRoomCandidate] = []
        for cand in candidates:
            t_res = thrill_map[cand.session_id]
            if t_res.is_ood:
                reason_hist[ReasonCode.OOD_REJECTED.value] = reason_hist.get(ReasonCode.OOD_REJECTED.value, 0) + 1
                continue
            snap = CarpoolSessionSnapshot(
                session_id=cand.session_id,
                open_ts=cand.open_ts,
                kickoff_ts=cand.kickoff_ts,
                query_ts=query_ts,
                min_party=cand.min_party,
                max_party=cand.max_party,
                current_players=cand.current_players,
                party_size=player.party_size,
                matched_rules=_build_rules_for_candidate(cand),
            )
            c_dec = self.carpool_urgency.evaluate_session(snap)
            carpool_map[cand.session_id] = c_dec
            reason_hist[c_dec.reason_code] = reason_hist.get(c_dec.reason_code, 0) + 1
            if c_dec.is_bookable:
                bookable_cands.append(cand)

        channel_inputs = [
            ChannelSignalCandidate(
                session_id=c.session_id,
                room_id=c.room_id,
                thrill_signal=thrill_map[c.session_id].calibrated_prob,
                carpool_signal=carpool_map[c.session_id].urgency_boost,
                historical_ctr=c.historical_ctr,
                display_position=c.display_position,
                exposure_count_24h=c.exposure_count_24h,
                hours_since_last_exposure=c.hours_since_last_exposure,
                already_played=c.room_id in player.recent_played_rooms,
            )
            for c in bookable_cands
        ]
        fusion_summary = self.fatigue_penalizer.fuse_channels(channel_inputs)
        fusion_map = self.fatigue_penalizer.by_session(fusion_summary)
        for res in fusion_summary.results:
            if res.reason_code == ReasonCode.REPEAT_FATIGUE_SUPPRESSED.value:
                reason_hist[res.reason_code] = reason_hist.get(res.reason_code, 0) + 1

        theme_pool = [
            ThemeCandidate(
                session_id=c.session_id,
                room_id=c.room_id,
                title=c.title,
                theme=c.theme,
                branch_id=c.branch_id,
                horror_level=c.horror_level,
                utility_score=fusion_map[c.session_id].fused_utility,
                relevance_label=c.relevance_label,
                tags=c.tags,
            )
            for c in bookable_cands
        ]

        # Counterfactual raw baseline (sorted purely by raw uncalibrated logit)
        raw_sorted = sorted(
            theme_pool,
            key=lambda tc: (-thrill_map[tc.session_id].raw_logit, tc.session_id),
        )
        raw_metrics = self.theme_spread.evaluate_metrics(raw_sorted, theme_pool, top_k=k)
        spread_plan = self.theme_spread.rerank(theme_pool, top_k=k)

        cand_by_id = {c.session_id: c for c in bookable_cands}
        branch_weights: dict[str, float] = {}
        for c in bookable_cands:
            branch_weights[c.branch_id] = branch_weights.get(c.branch_id, 0.0) + max(
                0.1, thrill_map[c.session_id].calibrated_prob
            )
        demands = [
            BranchDemand(
                branch_id=bid,
                demand_weight=w,
                max_capacity=edition.branch_slot_budgets.get(bid, 12),
            )
            for bid, w in sorted(branch_weights.items())
        ]
        quota_sessions = [
            SessionQuotaCandidate(
                session_id=item.session_id,
                branch_id=item.branch_id,
                gm_id=cand_by_id[item.session_id].gm_id,
                kickoff_ts=cand_by_id[item.session_id].kickoff_ts,
                duration_minutes=cand_by_id[item.session_id].duration_minutes,
            )
            for item in spread_plan.selected
        ]
        slot_budget = total_slots if total_slots is not None else max(len(quota_sessions), 1)
        quota_plan = self.gm_quota.allocate_and_admit(
            demands=demands,
            ordered_sessions=quota_sessions,
            total_slots=slot_budget,
        )

        admitted_set = set(quota_plan.admitted_session_ids)
        final_rows: list[dict[str, Any]] = []
        urgent_promoted = 0
        for item in spread_plan.selected:
            if item.session_id not in admitted_set:
                continue
            cand = cand_by_id[item.session_id]
            c_dec = carpool_map[item.session_id]
            if c_dec.winning_rule == "NEEDS_ONE_BOOST":
                urgent_promoted += 1
            final_rows.append(
                {
                    "rank": len(final_rows) + 1,
                    "session_id": cand.session_id,
                    "room_id": cand.room_id,
                    "title": cand.title,
                    "theme": cand.theme,
                    "branch_id": cand.branch_id,
                    "gm_id": cand.gm_id,
                    "mmr_score": round(item.mmr_score, 6),
                    "fused_utility": round(item.utility_score, 6),
                    "calibrated_prob": round(thrill_map[cand.session_id].calibrated_prob, 6),
                    "urgency_boost": round(c_dec.urgency_boost, 6),
                    "winning_rule": c_dec.winning_rule,
                    "minutes_to_kickoff": round(c_dec.minutes_to_kickoff, 2),
                }
            )

        ablation = AblationDelta(
            raw_ndcg_at_k=raw_metrics.ndcg_at_k,
            reranked_ndcg_at_k=spread_plan.metrics.ndcg_at_k,
            raw_ild=raw_metrics.ild_score,
            reranked_ild=spread_plan.metrics.ild_score,
            carpool_urgent_promoted=urgent_promoted,
            ood_rejected_count=len(thrill_report.ood_rejected_ids),
            fatigue_suppressed_count=fusion_summary.suppressed_count,
        )

        trace = self.trace_vault.record_trace(
            request_id=request_id,
            edition_id=edition.edition_id,
            config_hash=edition.config_hash,
            player_id=player.player_id,
            candidate_count=len(candidates),
            selected_count=len(final_rows),
            ndcg_at_k=spread_plan.metrics.ndcg_at_k,
            ild_score=spread_plan.metrics.ild_score,
            invalidated_caches=invalidated,
            ranked_session_ids=tuple(r["session_id"] for r in final_rows),
            reason_histogram=reason_hist,
            ablation=ablation,
            created_at=query_ts,
        )

        return {
            "request_id": request_id,
            "policy_stamp": edition.stamp().to_dict(),
            "final_ranking": final_rows,
            "ood_rejected_ids": list(thrill_report.ood_rejected_ids),
            "deferred_session_ids": list(quota_plan.deferred_session_ids),
            "diversity_metrics": spread_plan.metrics.to_dict(),
            "quota_plan": quota_plan.to_dict(),
            "calibration": {
                "temperature": thrill_report.temperature,
                "raw_ece": round(thrill_report.raw_ece, 6),
                "calibrated_ece": round(thrill_report.calibrated_ece, 6),
            },
            "ablation": ablation.to_dict(),
            "trace_id": trace.trace_id,
        }

    def publish_final_board(self, scenario: dict[str, Any]) -> dict[str, Any]:
        """Issue the weekend final board with host arrangements and event handling.

        Delegates to the ``final_board`` workflow reusing this pipeline's active
        policy stamp, theme-spread service and trace vault. The scenario script
        may contain the published baseline, concurrent batches, GM withdrawals,
        late stale rosters and backup/refill configuration.
        """
        return run_final_board_scenario(scenario, pipeline=self)


def run_weekend_ranking(
    dataset_path: str | Path,
    db_path: str | Path | None = None,
    policy_path: str | Path | None = None,
) -> dict[str, Any]:
    """Convenience runner loading a weekend scenario JSON file through EscapeRankPipeline."""
    raw = json.loads(Path(dataset_path).read_text(encoding="utf-8"))
    pipeline = EscapeRankPipeline(db_path=db_path, policy_path=policy_path)
    player = parse_player_profile(raw["player"])
    candidates = parse_candidate_list(raw["candidates"])
    return pipeline.rank_weekend_sessions(
        request_id=str(raw.get("request_id") or "cli-req"),
        player=player,
        candidates=candidates,
        query_ts=int(raw["query_ts"]),
        total_slots=raw.get("total_slots"),
        top_k=raw.get("top_k"),
    )
