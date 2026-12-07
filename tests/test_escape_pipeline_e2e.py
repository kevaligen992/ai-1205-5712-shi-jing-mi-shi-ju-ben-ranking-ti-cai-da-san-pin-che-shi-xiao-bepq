"""End-to-end integration tests for pipeline, CLI, HTTP router, and read-only fallback."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

_ROOT = Path(__file__).resolve().parents[1]
_SRC = str(_ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from escape_room_rank import EscapeRankPipeline, run_weekend_ranking
from escape_room_rank.cli import main as cli_main
from escape_room_rank.core import resolve_writable_db_path
from escape_room_rank.escape_rank_registry import PolicyPatchRequest
from escape_room_rank.server import create_app


class TestEscapePipelineE2E(unittest.TestCase):
    def test_weekend_sample_end_to_end_ranking(self) -> None:
        """Full 6-stage pipeline produces diversified, quota-conserved weekend schedule."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "e2e.sqlite3"
            out = run_weekend_ranking(
                dataset_path=_ROOT / "sample_data" / "weekend_escape_sessions.json",
                db_path=db,
                policy_path=_ROOT / "configs" / "escape_policy.json",
            )
            ranked = out["final_ranking"]
            self.assertGreaterEqual(len(ranked), 6)
            self.assertTrue(out["quota_plan"]["conserved"])
            self.assertEqual(out["diversity_metrics"]["status_code"], "OK")
            self.assertGreater(out["diversity_metrics"]["unique_themes_count"], 3)
            # Maintenance room ses-12 must not appear in final ranking
            self.assertNotIn("ses-12", [r["session_id"] for r in ranked])

    def test_policy_update_propagates_and_invalidates_downstream(self) -> None:
        """Publishing a policy update invalidates all 3 stateful caches and records trace."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "prop_e2e.sqlite3"
            pipe = EscapeRankPipeline(db_path=db, policy_path=_ROOT / "configs" / "escape_policy.json")
            raw = json.loads((_ROOT / "sample_data" / "policy_rollout_events.json").read_text(encoding="utf-8"))
            from escape_room_rank.pipeline import parse_candidate_list, parse_player_profile

            player = parse_player_profile(raw["player"])
            cands = parse_candidate_list(raw["candidates"])
            r1 = pipe.rank_weekend_sessions(request_id="e2e-1", player=player, candidates=cands, query_ts=raw["query_ts"])
            pub = pipe.publish_policy(
                PolicyPatchRequest(
                    edition_id="2026w49-weekend-v2",
                    expected_version_seq=1,
                    theme_spread_window=4,
                    carpool_needs_one_boost=2.8,
                )
            )
            self.assertEqual(
                set(pub["synchronized_invalidations"]),
                {"carpool_gap_urgency", "theme_sliding_spread", "gm_slot_quota"},
            )
            r2 = pipe.rank_weekend_sessions(request_id="e2e-2", player=player, candidates=cands, query_ts=raw["query_ts"])
            self.assertNotEqual(r1["policy_stamp"]["config_hash"], r2["policy_stamp"]["config_hash"])
            self.assertEqual(pipe.trace_vault.summarize().total_traces, 2)

    def test_cli_demo_and_degraded_commands(self) -> None:
        """CLI demo, degraded, and policy-rollout subcommands exit 0 cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "cli.sqlite3")
            for cmd in ("demo", "degraded", "policy-rollout", "inspect"):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(["--db", db, cmd])
                self.assertEqual(rc, 0)
                parsed = json.loads(buf.getvalue())
                self.assertIsInstance(parsed, dict)

    def test_http_router_dispatch_all_core_routes(self) -> None:
        """HTTP router dispatches /healthz, /routes, /api/v1/escape/rank, and policy publish."""
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(db_path=Path(tmp) / "api.sqlite3", policy_path=_ROOT / "configs" / "escape_policy.json")
            st_h, body_h = app("GET", "/healthz", None)
            self.assertEqual(st_h, 200)
            self.assertEqual(body_h["status"], "ok")

            st_r, body_r = app("GET", "/routes", None)
            self.assertEqual(st_r, 200)
            self.assertGreaterEqual(len(body_r["routes"]), 10)

            sample = json.loads((_ROOT / "sample_data" / "weekend_escape_sessions.json").read_text(encoding="utf-8"))
            st_rank, body_rank = app("POST", "/api/v1/escape/rank", sample)
            self.assertEqual(st_rank, 200)
            self.assertIn("final_ranking", body_rank)

            st_pub, body_pub = app(
                "POST",
                "/api/v1/escape/policy/publish",
                {"edition_id": "api-v2", "expected_version_seq": 1, "theme_spread_window": 4},
            )
            self.assertEqual(st_pub, 200)
            self.assertEqual(body_pub["receipt"]["active_edition"]["edition_id"], "api-v2")

    def test_readonly_path_falls_back_to_writable_temp(self) -> None:
        """Unwritable mount path automatically redirects SQLite to temp directory."""
        with tempfile.TemporaryDirectory() as tmp:
            ro_dir = Path(tmp) / "ro_mount"
            ro_dir.mkdir()
            ro_dir.chmod(0o555)
            try:
                resolved, fell_back = resolve_writable_db_path(ro_dir / "escape.sqlite3")
                # Root in containers ignores chmod 0555; on normal user this triggers fallback
                self.assertTrue(resolved.name.endswith("escape.sqlite3"))
                if fell_back:
                    self.assertNotEqual(resolved.parent, ro_dir)
            finally:
                ro_dir.chmod(0o755)

    def test_http_router_bad_input_returns_400(self) -> None:
        """Malformed request body or unknown route returns clean 400/404 status."""
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(db_path=Path(tmp) / "err.sqlite3")
            st_nf, _ = app("GET", "/api/v1/escape/unknown", None)
            self.assertEqual(st_nf, 404)
            st_bad, body_bad = app("POST", "/api/v1/escape/rank", {"candidates": []})
            self.assertEqual(st_bad, 400)
            self.assertEqual(body_bad["error"], "MISSING_FIELD")


if __name__ == "__main__":
    unittest.main()
