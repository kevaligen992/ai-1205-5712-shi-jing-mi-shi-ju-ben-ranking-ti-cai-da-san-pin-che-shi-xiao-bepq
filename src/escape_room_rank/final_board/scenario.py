"""Scenario JSON parsing and one-shot end-to-end runner for the final board.

The scenario document is the operational script for the weekend opening rush:

.. code-block:: json

    {
      "board_id": "...", "request_id": "...", "query_ts": 1733486400,
      "branch_quotas": {"branch_jing_an": 6},
      "gms": [{"gm_id": "gm-lin", "branch_id": "...", "themes": ["Horror"]}],
      "published_board": [ {session fields..., "gm_id": "gm-chen"} ],
      "batches": [ {"batch_id": "batch-a", "revision": 2, "sessions": [...]} ],
      "withdrawals": [ {"gm_id": "gm-lin", "event_ts": ..., "revision": 4} ],
      "late_rosters": [ {"roster_id": "r-old", "revision": 2, "assignments": [...]} ]
    }

The runner reuses the configured :class:`EscapeRankPipeline` for the active
policy stamp, theme-spread service and SQLite trace vault, so the audit trail
lands alongside the existing six-stage ranking traces.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from .contracts import (
    BoardBatch,
    BoardSession,
    GmProfile,
    GmWithdrawalEvent,
    RosterAssignment,
    ScheduleRoster,
)
from .service import FinalBoardService


# Tolerant key aliases so scenario authors / callers can use domain vocabulary.
_SESSION_ID_KEYS = ("session_id", "id", "sid")
_THEME_KEYS = ("theme", "theme_name")
_BRANCH_KEYS = ("branch_id", "branch", "store_id")
_GM_KEYS = ("gm_id", "gm", "host_gm_id", "host_id", "assigned_gm_id")
_PREFERRED_GM_KEYS = ("preferred_gm_id", "primary_gm_id", "roster_gm_id")


def _first(raw: dict[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return default


def parse_gm_profile(raw: dict[str, Any]) -> GmProfile:
    return GmProfile(
        gm_id=str(_first(raw, ("gm_id", "id", "host_id"), "")),
        branch_id=str(_first(raw, ("branch_id", "branch", "home_branch"), "")),
        eligible_branches=tuple(
            str(b) for b in (raw.get("eligible_branches") or raw.get("branches") or ())
        ),
        themes=tuple(str(t) for t in (raw.get("themes") or raw.get("qualified_themes") or ())),
        rating=float(raw.get("rating", raw.get("fit_score", 4.5))),
        active=bool(raw.get("active", raw.get("is_active", True))),
        note=str(raw.get("note", "")),
    )


def parse_board_session(raw: dict[str, Any], *, default_batch_id: str = "") -> BoardSession:
    gm_id = _first(raw, _GM_KEYS, None)
    preferred = _first(raw, _PREFERRED_GM_KEYS, None) or gm_id
    urgent_raw = raw.get("urgent", raw.get("needs_one", raw.get("is_gap_one")))
    tags = raw.get("tags") or ()
    return BoardSession(
        session_id=str(_first(raw, _SESSION_ID_KEYS, "")),
        theme=str(_first(raw, _THEME_KEYS, "Unknown")),
        branch_id=str(_first(raw, _BRANCH_KEYS, "")),
        kickoff_ts=int(raw["kickoff_ts"] if "kickoff_ts" in raw else raw.get("start_ts", 0)),
        duration_minutes=int(raw.get("duration_minutes", raw.get("duration", 90))),
        rank=int(raw.get("rank", raw.get("display_position", 10**6))),
        utility_score=float(raw.get("utility_score", raw.get("fused_utility", raw.get("score", 0.0)))),
        raw_score=(
            None
            if raw.get("raw_score", raw.get("raw_logit")) is None
            else float(raw.get("raw_score", raw.get("raw_logit")))
        ),
        relevance_label=int(raw.get("relevance_label", 1)),
        horror_level=float(raw.get("horror_level", 2.5)),
        title=str(raw.get("title", raw.get("room_id", ""))),
        room_id=str(raw.get("room_id", raw.get("session_id", ""))),
        preferred_gm_id=str(preferred) if preferred is not None else None,
        gm_id=str(gm_id) if gm_id is not None else None,
        current_players=int(raw.get("current_players", 0)),
        min_party=int(raw.get("min_party", 0)),
        max_party=int(raw.get("max_party", 6)),
        open_ts=int(raw.get("open_ts", 0)),
        query_ts=None if raw.get("query_ts") is None else int(raw["query_ts"]),
        party_size=int(raw.get("party_size", 1)),
        urgent=None if urgent_raw is None else bool(urgent_raw),
        batch_id=str(raw.get("batch_id", default_batch_id) or default_batch_id),
        tags=tuple(str(t) for t in tags),
    )


def parse_branch_quotas(raw: dict[str, Any] | None) -> dict[str, int]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        # Accept either {branch: quota} or {branch: {"quota": n}}.
        out: dict[str, int] = {}
        for key, value in raw.items():
            if isinstance(value, dict):
                out[str(key)] = int(value.get("quota", value.get("capacity", 0)))
            else:
                out[str(key)] = int(value)
        return out
    return {}


def parse_schedule_roster(raw: dict[str, Any]) -> ScheduleRoster:
    """Parse one late-arriving schedule roster document."""
    assignments_raw = raw.get("assignments") or raw.get("roster_lines") or raw.get("lines") or []
    assignments = tuple(
        RosterAssignment(
            session_id=str(_first(line, _SESSION_ID_KEYS, "")),
            gm_id=str(_first(line, _GM_KEYS, "gm-unknown")),
        )
        for line in assignments_raw
    )
    return ScheduleRoster(
        roster_id=str(raw.get("roster_id", raw.get("id", "late-roster"))),
        assignments=assignments,
        revision=None if raw.get("revision") is None else int(raw["revision"]),
        as_of_ts=None if raw.get("as_of_ts") is None else int(raw["as_of_ts"]),
        arrived_ts=None if raw.get("arrived_ts") is None else int(raw["arrived_ts"]),
    )


# Backward-compatible private alias.
_parse_roster = parse_schedule_roster


def build_final_board_service(
    scenario: dict[str, Any],
    *,
    db_path: str | Path | None = None,
    policy_path: str | Path | None = None,
    pipeline: Any | None = None,
) -> FinalBoardService:
    """Construct a :class:`FinalBoardService` wired to policy/theme/trace stack."""
    if pipeline is None:
        # Import lazily to keep the final_board package cycle-free at import time.
        from escape_room_rank.pipeline import EscapeRankPipeline

        pipeline = EscapeRankPipeline(db_path=db_path, policy_path=policy_path)

    edition = pipeline.registry.current_edition()
    gms_raw = scenario.get("gms") or scenario.get("gm_roster") or scenario.get("hosts") or []
    gms = [parse_gm_profile(g) for g in gms_raw]
    quotas = parse_branch_quotas(
        scenario.get("branch_quotas")
        or scenario.get("quotas")
        or scenario.get("store_quotas")
        or edition.branch_slot_budgets
    )

    return FinalBoardService(
        gms=gms,
        branch_quotas=quotas,
        query_ts=int(scenario.get("query_ts", 0) or 0),
        urgent_minutes=int(
            scenario.get("carpool_urgent_minutes", edition.carpool_urgent_minutes)
        ),
        top_k=int(scenario.get("top_k", edition.top_k)),
        spread_window=int(scenario.get("theme_spread_window", edition.theme_spread_window)),
        mmr_lambda=float(scenario.get("mmr_lambda", edition.mmr_lambda)),
        theme_service=pipeline.theme_spread,
        trace_service=pipeline.trace_vault,
        edition_id=edition.edition_id,
        config_hash=edition.config_hash,
        player_id=str(
            (scenario.get("player") or {}).get("player_id", "weekend-board-player")
            if isinstance(scenario.get("player"), dict)
            else scenario.get("player_id", "weekend-board-player")
        ),
        board_id=str(scenario.get("board_id", scenario.get("request_id", "weekend-final-board"))),
        request_id=str(scenario.get("request_id", "weekend-final-board")),
    )


def run_final_board_scenario(
    scenario_or_path: dict[str, Any] | str | Path,
    *,
    db_path: str | Path | None = None,
    policy_path: str | Path | None = None,
    pipeline: Any | None = None,
) -> dict[str, Any]:
    """Execute the full final-board event script and return a JSON-serializable dict."""
    if isinstance(scenario_or_path, (str, Path)):
        scenario = json.loads(Path(scenario_or_path).read_text(encoding="utf-8"))
    else:
        scenario = dict(scenario_or_path)

    service = build_final_board_service(
        scenario, db_path=db_path, policy_path=policy_path, pipeline=pipeline
    )

    published_raw = scenario.get("published_board") or scenario.get("committed_board") or scenario.get(
        "initial_board"
    ) or []
    if published_raw:
        published_sessions = [
            parse_board_session(item, default_batch_id="published") for item in published_raw
        ]
        service.seed_published_board(
            published_sessions,
            revision=int(scenario.get("published_revision", 1)),
            published_at_ts=int(scenario.get("published_at_ts", scenario.get("query_ts", 0))),
        )

    batches_raw = scenario.get("batches") or scenario.get("batch_publishes") or []
    batch_objects: list[BoardBatch] = []
    for raw_batch in batches_raw:
        batch_id = str(raw_batch.get("batch_id", raw_batch.get("id", "batch")))
        sessions = tuple(
            parse_board_session(item, default_batch_id=batch_id)
            for item in (raw_batch.get("sessions") or raw_batch.get("items") or [])
        )
        batch = BoardBatch(
            batch_id=batch_id,
            sessions=sessions,
            revision=int(raw_batch.get("revision", 0)),
            published_at_ts=int(raw_batch.get("published_at_ts", scenario.get("query_ts", 0))),
        )
        batch_objects.append(batch)
        service.publish_batch(batch)

    # Metrics baseline immediately after all batch publishes, before any withdrawal.
    if batch_objects or published_raw:
        service.snapshot_metrics("after_batches_pre_withdrawal")

    withdrawals_raw = scenario.get("withdrawals") or scenario.get("gm_withdrawals") or []
    for raw_event in withdrawals_raw:
        event = GmWithdrawalEvent(
            gm_id=str(raw_event["gm_id"]),
            event_ts=int(raw_event.get("event_ts", scenario.get("query_ts", 0))),
            revision=int(raw_event.get("revision", 0)),
            reason=str(raw_event.get("reason", "GM_TEMPORARY_WITHDRAWAL")),
        )
        service.withdraw_gm(event)

    rosters_raw = scenario.get("late_rosters") or scenario.get("stale_rosters") or scenario.get(
        "roster_events"
    ) or []
    for raw_roster in rosters_raw:
        service.ingest_roster(_parse_roster(raw_roster))

    audit = service.recompute_theme_audit(
        request_id=str(scenario.get("audit_request_id", f"{service.request_id}-theme-audit")),
        created_at=int(scenario.get("audit_ts", scenario.get("query_ts", 0))),
    )

    result = service.build_result(audit=audit)
    return result.to_dict()


# Convenience alias matching the Chinese task wording ("出具终榜").
publish_weekend_final_board = run_final_board_scenario
run_weekend_final_board = run_final_board_scenario
