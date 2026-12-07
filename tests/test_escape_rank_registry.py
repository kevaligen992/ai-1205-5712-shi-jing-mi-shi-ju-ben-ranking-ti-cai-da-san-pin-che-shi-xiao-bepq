"""Unit tests for escape_rank_registry ( policy hashing & optimistic locking)."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from escape_room_rank.carpool_gap_urgency import CarpoolGapUrgencyService, CarpoolSessionSnapshot
from escape_room_rank.core import StalePolicyError, ValidationError
from escape_room_rank.escape_rank_registry import EscapeRankRegistryService, PolicyPatchRequest
from escape_room_rank.gm_slot_quota import BranchDemand, GmSlotQuotaService
from escape_room_rank.theme_sliding_spread import ThemeCandidate, ThemeSlidingSpreadService


class TestEscapeRankRegistry(unittest.TestCase):
    def test_bootstrap_creates_active_edition_with_hash(self) -> None:
        """Bootstrapping initializes version_seq=1 and deterministic 16-char config_hash."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "reg.sqlite3"
            reg = EscapeRankRegistryService(db_path=db)
            ed = reg.current_edition()
            self.assertEqual(ed.version_seq, 1)
            self.assertEqual(ed.status, "ACTIVE")
            self.assertEqual(len(ed.config_hash), 16)

    def test_policy_edition_hash_invalidates_caches(self) -> None:
        """Publishing a new policy hash invalidates carpool, theme spread, and gm quota caches."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "prop.sqlite3"
            reg = EscapeRankRegistryService(db_path=db)
            e1 = reg.current_edition()

            carpool = CarpoolGapUrgencyService(e1.edition_id, e1.config_hash, e1.carpool_needs_one_boost, e1.carpool_urgent_minutes)
            spread = ThemeSlidingSpreadService(e1.edition_id, e1.config_hash, e1.theme_spread_window, e1.mmr_lambda, e1.top_k)
            quota = GmSlotQuotaService(e1.edition_id, e1.config_hash, e1.branch_slot_budgets)

            snap = CarpoolSessionSnapshot("s1", 1000, 2200, 1600, 5, 6, 4, 2)
            carpool.evaluate_session(snap)
            spread.rerank([ThemeCandidate("s1", "r1", "T1", "Horror", "b1", 3.0, 1.0)])
            quota.allocate_and_admit([BranchDemand("b1", 1.0, 5)], [], total_slots=2)
            self.assertEqual(carpool.cache_size(), 1)
            self.assertEqual(spread.cache_size(), 1)
            self.assertEqual(quota.cache_size(), 1)

            receipt = reg.publish_update(
                PolicyPatchRequest(
                    edition_id="2026w49-v2",
                    expected_version_seq=1,
                    theme_spread_window=4,
                    carpool_needs_one_boost=2.7,
                )
            )
            e2 = receipt.active_edition
            self.assertNotEqual(e1.config_hash, e2.config_hash)
            self.assertEqual(
                set(receipt.invalidated_modules),
                {"carpool_gap_urgency", "theme_sliding_spread", "gm_slot_quota"},
            )

            self.assertTrue(carpool.sync_policy(e2.edition_id, e2.config_hash, e2.carpool_needs_one_boost, e2.carpool_urgent_minutes))
            self.assertTrue(spread.sync_policy(e2.edition_id, e2.config_hash, e2.theme_spread_window, e2.mmr_lambda, e2.top_k))
            self.assertTrue(quota.sync_policy(e2.edition_id, e2.config_hash, e2.branch_slot_budgets))
            self.assertEqual(carpool.cache_size(), 0)
            self.assertEqual(spread.cache_size(), 0)
            self.assertEqual(quota.cache_size(), 0)

    def test_stale_expected_version_rejected(self) -> None:
        """Optimistic version check rejects updates carrying an outdated version_seq."""
        with tempfile.TemporaryDirectory() as tmp:
            reg = EscapeRankRegistryService(db_path=Path(tmp) / "stale.sqlite3")
            reg.publish_update(PolicyPatchRequest(edition_id="v2", expected_version_seq=1, top_k=8))
            with self.assertRaises(StalePolicyError):
                reg.publish_update(PolicyPatchRequest(edition_id="v3", expected_version_seq=1, top_k=6))

    def test_rollback_restores_prior_config_hash(self) -> None:
        """Rollback reactivates target edition with its exact original config_hash."""
        with tempfile.TemporaryDirectory() as tmp:
            reg = EscapeRankRegistryService(db_path=Path(tmp) / "rb.sqlite3")
            v1 = reg.current_edition()
            reg.publish_update(PolicyPatchRequest(edition_id="v2", expected_version_seq=1, theme_spread_window=5))
            rb = reg.rollback(v1.edition_id)
            self.assertEqual(rb.active_edition.edition_id, v1.edition_id)
            self.assertEqual(rb.active_edition.config_hash, v1.config_hash)
            self.assertEqual(rb.active_edition.theme_spread_window, v1.theme_spread_window)

    def test_invalid_policy_bounds_rejected(self) -> None:
        """Out-of-bounds window or lambda values fail validation before touching SQLite."""
        with tempfile.TemporaryDirectory() as tmp:
            reg = EscapeRankRegistryService(db_path=Path(tmp) / "val.sqlite3")
            with self.assertRaises(ValidationError):
                reg.publish_update(PolicyPatchRequest(edition_id="bad", theme_spread_window=99))

    def test_propagation_events_persisted_across_reopen(self) -> None:
        """Propagation log survives closing and reopening EscapeRankRegistryService."""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "persist.sqlite3"
            reg1 = EscapeRankRegistryService(db_path=db)
            reg1.publish_update(PolicyPatchRequest(edition_id="v2", expected_version_seq=1, mmr_lambda=0.5))
            reg2 = EscapeRankRegistryService(db_path=db)
            events = reg2.propagation_events()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["to_edition"], "v2")


if __name__ == "__main__":
    unittest.main()
