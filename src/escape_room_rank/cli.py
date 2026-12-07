"""Structured CLI entrypoints for escape room ranking, degraded tests, and policy rollouts."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from escape_room_rank.escape_rank_registry import PolicyPatchRequest
from escape_room_rank.final_board import run_final_board_scenario

from .pipeline import EscapeRankPipeline, parse_candidate_list, parse_player_profile, run_weekend_ranking


def _default_sample_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "sample_data"


def _default_policy_path() -> Path:
    return Path(__file__).resolve().parents[2] / "configs" / "escape_policy.json"


def run_demo_command(sample_dir: Path, db_path: str | None, policy_path: Path) -> dict[str, Any]:
    dataset = sample_dir / "weekend_escape_sessions.json"
    return run_weekend_ranking(dataset_path=dataset, db_path=db_path, policy_path=policy_path)


def run_final_board_command(
    sample_dir: Path,
    db_path: str | None,
    policy_path: Path,
    scenario_path: str | Path | None = None,
) -> dict[str, Any]:
    """Issue the weekend final board with GM arrangements and the full event script."""
    dataset = Path(scenario_path) if scenario_path else sample_dir / "weekend_final_board.json"
    return run_final_board_scenario(dataset, db_path=db_path, policy_path=policy_path)


def run_degraded_command(sample_dir: Path, db_path: str | None, policy_path: Path) -> dict[str, Any]:
    dataset = sample_dir / "dirty_degraded_sessions.json"
    raw = json.loads(dataset.read_text(encoding="utf-8"))
    pipeline = EscapeRankPipeline(db_path=db_path, policy_path=policy_path)
    results = []
    for case in raw.get("cases", []):
        player = parse_player_profile(case["player"])
        candidates = parse_candidate_list(case["candidates"])
        res = pipeline.rank_weekend_sessions(
            request_id=str(case["case_id"]),
            player=player,
            candidates=candidates,
            query_ts=int(case["query_ts"]),
            total_slots=case.get("total_slots"),
            top_k=case.get("top_k"),
        )
        results.append(res)
    return {
        "scenario": "dirty_degraded_sessions",
        "case_count": len(results),
        "cases": results,
        "trace_summary": pipeline.trace_vault.summarize().to_dict(),
    }


def run_policy_rollout_command(sample_dir: Path, db_path: str | None, policy_path: Path) -> dict[str, Any]:
    dataset = sample_dir / "policy_rollout_events.json"
    raw = json.loads(dataset.read_text(encoding="utf-8"))
    pipeline = EscapeRankPipeline(db_path=db_path, policy_path=policy_path)
    player = parse_player_profile(raw["player"])
    candidates = parse_candidate_list(raw["candidates"])

    baseline = pipeline.rank_weekend_sessions(
        request_id="rollout-baseline",
        player=player,
        candidates=candidates,
        query_ts=int(raw["query_ts"]),
    )
    patch_raw = raw["patch"]
    patch = PolicyPatchRequest(
        edition_id=str(patch_raw["edition_id"]),
        expected_version_seq=int(patch_raw["expected_version_seq"]),
        theme_spread_window=patch_raw.get("theme_spread_window"),
        mmr_lambda=patch_raw.get("mmr_lambda"),
        carpool_needs_one_boost=patch_raw.get("carpool_needs_one_boost"),
        carpool_urgent_minutes=patch_raw.get("carpool_urgent_minutes"),
        reason=str(patch_raw.get("reason", "rollout_test")),
        timestamp=int(patch_raw.get("timestamp", 1733400300)),
    )
    pub_out = pipeline.publish_policy(patch)
    updated = pipeline.rank_weekend_sessions(
        request_id="rollout-updated",
        player=player,
        candidates=candidates,
        query_ts=int(raw["query_ts"]),
    )
    rb_out = pipeline.rollback_policy(baseline["policy_stamp"]["edition_id"], timestamp=1733400900)
    return {
        "baseline_stamp": baseline["policy_stamp"],
        "publish_result": pub_out,
        "updated_stamp": updated["policy_stamp"],
        "rollback_result": rb_out,
        "propagation_events": pipeline.registry.propagation_events(limit=10),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="escape-room-rank", description="Escape room weekend reranking CLI")
    parser.add_argument("--db", default=None, help="SQLite WAL file path (defaults to temp dir)")
    parser.add_argument("--policy", default=str(_default_policy_path()), help="Seed policy JSON path")
    parser.add_argument("--sample-dir", default=str(_default_sample_dir()), help="Sample data directory")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run weekend ranking on sample_data/weekend_escape_sessions.json")
    sub.add_parser("degraded", help="Run dirty/degraded scenarios (OOD, extremes, empty sets)")
    sub.add_parser("policy-rollout", help="Run policy update, cache invalidation, and rollback")
    final_board = sub.add_parser(
        "final-board",
        help="Issue the final board with GM arrangements, batch publish, withdrawal refill and audit",
    )
    final_board.add_argument(
        "scenario",
        nargs="?",
        default=None,
        help="Final-board scenario JSON path (default: sample_data/weekend_final_board.json)",
    )
    final_board.add_argument(
        "--scenario-path",
        dest="scenario_path",
        default=None,
        help="Alternative way to pass the final-board scenario JSON path",
    )
    sub.add_parser("inspect", help="Inspect active policy and recent rerank traces")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    sample_dir = Path(args.sample_dir)
    policy_path = Path(args.policy)

    if args.command == "demo":
        out = run_demo_command(sample_dir, args.db, policy_path)
    elif args.command == "final-board":
        scenario_arg = getattr(args, "scenario_path", None) or getattr(args, "scenario", None)
        out = run_final_board_command(sample_dir, args.db, policy_path, scenario_arg)
    elif args.command == "degraded":
        out = run_degraded_command(sample_dir, args.db, policy_path)
    elif args.command == "policy-rollout":
        out = run_policy_rollout_command(sample_dir, args.db, policy_path)
    elif args.command == "inspect":
        pipe = EscapeRankPipeline(db_path=args.db, policy_path=policy_path)
        out = {
            "active_policy": pipe.registry.current_edition().to_dict(),
            "history": pipe.registry.history(),
            "traces": pipe.trace_vault.summarize().to_dict(),
        }
    else:
        parser.error(f"Unsupported command: {args.command}")
        return 2

    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
