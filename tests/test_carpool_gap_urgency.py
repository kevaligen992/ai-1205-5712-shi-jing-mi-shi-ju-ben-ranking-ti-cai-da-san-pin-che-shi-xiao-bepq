"""Unit tests for carpool_gap_urgency."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from escape_room_rank.carpool_gap_urgency import (
    CarpoolGapUrgencyService,
    CarpoolRuleCandidate,
    CarpoolSessionSnapshot,
)
from escape_room_rank.core import ReasonCode


class TestCarpoolGapUrgency(unittest.TestCase):
    def test_half_open_kickoff_window_boundaries(self) -> None:
        """Booking window [open_ts, kickoff_ts) includes open_ts and excludes kickoff_ts."""
        svc = CarpoolGapUrgencyService(edition_id="e1", config_hash="h1")
        open_ts, kickoff_ts = 1733479200, 1733486400

        at_open, _ = svc.check_window(open_ts, kickoff_ts, open_ts)
        at_kickoff, _ = svc.check_window(open_ts, kickoff_ts, kickoff_ts)
        before_open, _ = svc.check_window(open_ts, kickoff_ts, open_ts - 1)
        adjacent_open, _ = svc.check_window(kickoff_ts, kickoff_ts + 3600, kickoff_ts)

        self.assertTrue(at_open)
        self.assertFalse(at_kickoff)
        self.assertFalse(before_open)
        self.assertTrue(adjacent_open)

        snap_edge = CarpoolSessionSnapshot(
            session_id="ses-kickoff",
            open_ts=open_ts,
            kickoff_ts=kickoff_ts,
            query_ts=kickoff_ts,
            min_party=4,
            max_party=6,
            current_players=4,
            party_size=2,
        )
        dec = svc.evaluate_session(snap_edge)
        self.assertFalse(dec.is_bookable)
        self.assertEqual(dec.reason_code, ReasonCode.OUTSIDE_WINDOW.value)

    def test_rule_priority_order_invariance(self) -> None:
        """Shuffling matched rule order never changes the winning arbitrated rule."""
        svc = CarpoolGapUrgencyService(edition_id="e1", config_hash="h1")
        r_early = CarpoolRuleCandidate(rule_id="r-early", rule_kind="EARLY_BIRD_BONUS", boost_delta=0.4)
        r_boost = CarpoolRuleCandidate(rule_id="r-need1", rule_kind="NEEDS_ONE_BOOST", boost_delta=1.8)
        r_nogm = CarpoolRuleCandidate(rule_id="r-nogm", rule_kind="NO_GM_HOLD", blocks_booking=True)
        r_maint = CarpoolRuleCandidate(rule_id="r-maint", rule_kind="MAINTENANCE_LOCK", blocks_booking=True)

        w1, ov1 = svc.arbitrate([r_early, r_boost, r_nogm, r_maint])
        w2, ov2 = svc.arbitrate([r_maint, r_nogm, r_boost, r_early])
        self.assertEqual(w1.rule_kind, "MAINTENANCE_LOCK")
        self.assertEqual(w2.rule_kind, "MAINTENANCE_LOCK")
        self.assertEqual(ov1, ov2)

        snap_a = CarpoolSessionSnapshot(
            session_id="ses-conf",
            open_ts=1000,
            kickoff_ts=2800,
            query_ts=2000,
            min_party=4,
            max_party=6,
            current_players=4,
            party_size=2,
            matched_rules=(r_early, r_nogm),
        )
        snap_b = CarpoolSessionSnapshot(
            session_id="ses-conf",
            open_ts=1000,
            kickoff_ts=2800,
            query_ts=2000,
            min_party=4,
            max_party=6,
            current_players=4,
            party_size=2,
            matched_rules=(r_nogm, r_early),
        )
        dec_a = svc.evaluate_session(snap_a)
        dec_b = svc.evaluate_session(snap_b)
        self.assertFalse(dec_a.is_bookable)
        self.assertEqual(dec_a.winning_rule, dec_b.winning_rule)
        self.assertEqual(dec_a.reason_code, ReasonCode.NO_GM_HOLD.value)

    def test_needs_one_player_urgency_boost(self) -> None:
        """Session missing 1 player close to kickoff receives NEEDS_ONE_BOOST."""
        svc = CarpoolGapUrgencyService(edition_id="e1", config_hash="h1", needs_one_boost=2.0, urgent_minutes=45)
        snap = CarpoolSessionSnapshot(
            session_id="ses-need1",
            open_ts=1733479200,
            kickoff_ts=1733487600,
            query_ts=1733486400,  # 20 min left
            min_party=5,
            max_party=6,
            current_players=4,
            party_size=2,
        )
        dec = svc.evaluate_session(snap)
        self.assertTrue(dec.is_bookable)
        self.assertEqual(dec.winning_rule, "NEEDS_ONE_BOOST")
        self.assertEqual(dec.reason_code, ReasonCode.NEEDS_ONE_BOOST.value)
        self.assertGreater(dec.urgency_boost, 1.2)

    def test_far_kickoff_does_not_trigger_needs_one_boost(self) -> None:
        """Session 120 minutes away stays STANDARD_OPEN when urgent_minutes=45."""
        svc = CarpoolGapUrgencyService(edition_id="e1", config_hash="h1", needs_one_boost=2.0, urgent_minutes=45)
        snap = CarpoolSessionSnapshot(
            session_id="ses-far",
            open_ts=1733479200,
            kickoff_ts=1733493600,
            query_ts=1733486400,  # 120 min left
            min_party=5,
            max_party=6,
            current_players=4,
            party_size=2,
        )
        dec = svc.evaluate_session(snap)
        self.assertTrue(dec.is_bookable)
        self.assertEqual(dec.winning_rule, "STANDARD_OPEN")
        self.assertEqual(dec.urgency_boost, 0.0)

    def test_party_exceeds_remaining_seats_rejected(self) -> None:
        """Party larger than remaining seats is marked unbookable even inside window."""
        svc = CarpoolGapUrgencyService(edition_id="e1", config_hash="h1")
        snap = CarpoolSessionSnapshot(
            session_id="ses-full",
            open_ts=1000,
            kickoff_ts=5000,
            query_ts=3000,
            min_party=4,
            max_party=6,
            current_players=5,
            party_size=2,
        )
        dec = svc.evaluate_session(snap)
        self.assertFalse(dec.is_bookable)
        self.assertEqual(dec.urgency_boost, 0.0)

    def test_policy_sync_clears_cache_on_hash_change(self) -> None:
        """Changing config_hash invalidates cached urgency decisions."""
        svc = CarpoolGapUrgencyService(edition_id="v1", config_hash="hash_a", needs_one_boost=1.5, urgent_minutes=45)
        snap = CarpoolSessionSnapshot(
            session_id="ses-cache",
            open_ts=1000,
            kickoff_ts=2200,
            query_ts=1600,
            min_party=5,
            max_party=6,
            current_players=4,
            party_size=2,
        )
        d1 = svc.evaluate_session(snap)
        d2 = svc.evaluate_session(snap)
        self.assertFalse(d1.cache_hit)
        self.assertTrue(d2.cache_hit)
        self.assertEqual(svc.cache_size(), 1)

        invalidated = svc.sync_policy("v2", "hash_b", needs_one_boost=3.0, urgent_minutes=45)
        self.assertTrue(invalidated)
        self.assertEqual(svc.cache_size(), 0)
        d3 = svc.evaluate_session(snap)
        self.assertFalse(d3.cache_hit)
        self.assertGreater(d3.urgency_boost, d1.urgency_boost)


if __name__ == "__main__":
    unittest.main()
