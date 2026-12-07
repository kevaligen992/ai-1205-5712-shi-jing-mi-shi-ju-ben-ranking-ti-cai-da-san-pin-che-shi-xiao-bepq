"""Unit tests for escape_rerank_trace persistence, idempotency, and snapshot export."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from escape_room_rank.escape_rerank_trace import AblationDelta, EscapeRerankTraceService


class TestEscapeRerankTrace(unittest.TestCase):
    def test_record_and_fetch_trace_roundtrip(self) -> None:
        """Persisted rerank trace round-trips intact from SQLite WAL."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = EscapeRerankTraceService(db_path=Path(tmp) / "trc.sqlite3")
            ablation = AblationDelta(0.75, 0.88, 0.35, 0.72, 2, 1, 1)
            entry = svc.record_trace(
                request_id="req-101",
                edition_id="ed-1",
                config_hash="abc12345",
                player_id="ply-1",
                candidate_count=10,
                selected_count=6,
                ndcg_at_k=0.88,
                ild_score=0.72,
                invalidated_caches=("carpool_gap_urgency",),
                ranked_session_ids=("s1", "s2", "s3"),
                reason_histogram={"OK": 5, "OOD_REJECTED": 1},
                ablation=ablation,
            )
            fetched = svc.get_trace(entry.trace_id)
            self.assertIsNotNone(fetched)
            assert fetched is not None
            self.assertEqual(fetched.ranked_session_ids, ("s1", "s2", "s3"))
            self.assertEqual(fetched.ablation.carpool_urgent_promoted, 2)

    def test_idempotent_trace_upsert_no_duplicates(self) -> None:
        """Re-recording the same (request_id, edition_id, config_hash) stays idempotent."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = EscapeRerankTraceService(db_path=Path(tmp) / "idem.sqlite3")
            for _ in range(2):
                svc.record_trace(
                    request_id="req-same",
                    edition_id="ed-1",
                    config_hash="hash-1",
                    player_id="ply-1",
                    candidate_count=5,
                    selected_count=4,
                    ndcg_at_k=0.81,
                    ild_score=0.65,
                    invalidated_caches=(),
                    ranked_session_ids=("s1", "s2"),
                    reason_histogram={"OK": 4},
                )
            summary = svc.summarize()
            self.assertEqual(summary.total_traces, 1)

    def test_summarize_aggregates_ood_and_invalidations(self) -> None:
        """Summary aggregates mean NDCG, mean ILD, OOD counts, and cache invalidations."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = EscapeRerankTraceService(db_path=Path(tmp) / "agg.sqlite3")
            svc.record_trace(
                request_id="r1",
                edition_id="ed-1",
                config_hash="h1",
                player_id="p1",
                candidate_count=6,
                selected_count=5,
                ndcg_at_k=0.80,
                ild_score=0.60,
                invalidated_caches=("carpool_gap_urgency", "theme_sliding_spread"),
                ranked_session_ids=("s1",),
                reason_histogram={"OK": 5},
                ablation=AblationDelta(0.7, 0.8, 0.4, 0.6, 1, 2, 0),
            )
            svc.record_trace(
                request_id="r2",
                edition_id="ed-1",
                config_hash="h1",
                player_id="p2",
                candidate_count=6,
                selected_count=4,
                ndcg_at_k=0.90,
                ild_score=0.80,
                invalidated_caches=("gm_slot_quota",),
                ranked_session_ids=("s2",),
                reason_histogram={"OK": 4},
                ablation=AblationDelta(0.8, 0.9, 0.5, 0.8, 1, 1, 1),
            )
            summary = svc.summarize(edition_id="ed-1")
            self.assertEqual(summary.total_traces, 2)
            self.assertAlmostEqual(summary.mean_ndcg, 0.85, places=6)
            self.assertAlmostEqual(summary.mean_ild, 0.70, places=6)
            self.assertEqual(summary.total_ood_rejected, 3)
            self.assertEqual(summary.total_cache_invalidations, 3)

    def test_atomic_snapshot_export_writes_valid_json(self) -> None:
        """export_snapshot writes atomic JSON file readable with json.loads."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "exp.sqlite3"
            out_file = Path(tmp) / "snapshot.json"
            svc = EscapeRerankTraceService(db_path=db)
            svc.record_trace(
                request_id="r-exp",
                edition_id="ed-1",
                config_hash="h1",
                player_id="p1",
                candidate_count=3,
                selected_count=3,
                ndcg_at_k=0.92,
                ild_score=0.77,
                invalidated_caches=(),
                ranked_session_ids=("s1", "s2", "s3"),
                reason_histogram={"OK": 3},
            )
            res = svc.export_snapshot(out_file)
            loaded = json.loads(Path(res["written_path"]).read_text(encoding="utf-8"))
            self.assertEqual(loaded["total_traces"], 1)
            self.assertEqual(loaded["entries"][0]["request_id"], "r-exp")

    def test_empty_vault_returns_zero_summary(self) -> None:
        """Querying an empty trace vault returns empty zeroed TraceQuerySummary."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = EscapeRerankTraceService(db_path=Path(tmp) / "empty.sqlite3")
            summary = svc.summarize()
            self.assertEqual(summary.total_traces, 0)
            self.assertEqual(summary.mean_ndcg, 0.0)
            self.assertEqual(summary.entries, ())

    def test_missing_trace_id_returns_none(self) -> None:
        """Looking up an unknown trace_id returns None cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = EscapeRerankTraceService(db_path=Path(tmp) / "miss.sqlite3")
            self.assertIsNone(svc.get_trace("trc-does-not-exist"))


if __name__ == "__main__":
    unittest.main()
