"""Unit and reference-parity tests for room_thrill_scorer."""

from __future__ import annotations

from decimal import Decimal
import math
from pathlib import Path
import sys
import unittest

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from escape_room_rank.core import ReasonCode
from escape_room_rank.room_thrill_scorer import (
    EscapeRoomCandidate,
    PlayerProfile,
    RoomThrillScorerService,
)


def _sample_player() -> PlayerProfile:
    return PlayerProfile(
        player_id="ply-test-01",
        party_size=4,
        horror_tolerance=3.0,
        preferred_puzzle_density=3.5,
        preferred_themes=("Horror", "Mystery"),
        preferred_branch="branch_jing_an",
    )


def _make_candidate(
    session_id: str,
    *,
    horror_level: float = 3.0,
    puzzle_density: float = 3.5,
    min_party: int = 3,
    max_party: int = 6,
    duration_minutes: int = 90,
    raw_recall_logit: float | None = None,
    relevance_label: int = 1,
) -> EscapeRoomCandidate:
    return EscapeRoomCandidate(
        session_id=session_id,
        room_id=f"rm-{session_id}",
        title=f"Room {session_id}",
        theme="Horror",
        branch_id="branch_jing_an",
        gm_id="gm-1",
        horror_level=horror_level,
        puzzle_density=puzzle_density,
        min_party=min_party,
        max_party=max_party,
        duration_minutes=duration_minutes,
        current_players=2,
        open_ts=1733479200,
        kickoff_ts=1733488200,
        base_rating=4.7,
        raw_recall_logit=raw_recall_logit,
        relevance_label=relevance_label,
    )


class TestRoomThrillScorer(unittest.TestCase):
    def test_extreme_logits_softmax_stability(self) -> None:
        """+-500 extreme logits must not produce NaN/Inf and must match Decimal oracle."""
        svc = RoomThrillScorerService(temperature=1.0)
        extreme_logits = [500.0, 498.5, -500.0, 0.0]
        probs = svc.compute_softmax(extreme_logits, temperature=1.0)
        self.assertEqual(len(probs), 4)
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)

        # High-precision Decimal oracle comparison (shifted by max=500)
        exps_dec = [Decimal(str(x - 500.0)).exp() for x in extreme_logits]
        denom_dec = sum(exps_dec)
        oracle = [float(v / denom_dec) for v in exps_dec]
        for got, ref in zip(probs, oracle):
            self.assertLess(abs(got - ref), 1e-6)

        lse = svc.compute_log_sum_exp(extreme_logits)
        self.assertTrue(math.isfinite(lse))
        self.assertAlmostEqual(lse, 500.0 + float(denom_dec.ln()), places=6)

    def test_naive_exp_overflow_counterexample(self) -> None:
        """ anti-naive check: raw math.exp(500) overflows while stabilized_softmax succeeds."""
        with self.assertRaises(OverflowError):
            _ = math.exp(800.0)
        svc = RoomThrillScorerService(temperature=1.0)
        probs = svc.compute_softmax([800.0, 799.0, -800.0], temperature=1.0)
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)

    def test_temperature_calibration_and_ood_rejection(self) -> None:
        """Temperature scaling lowers ECE and synthetic OOD features trigger OOD_REJECTED."""
        svc = RoomThrillScorerService(temperature=1.0, ood_distance_threshold=3.4)
        logits = [4.0, 3.2, 2.8, -2.5, -3.5, 3.6]
        labels = [1, 0, 1, 0, 0, 0]
        raw_probs = [1.0 / (1.0 + math.exp(-x)) for x in logits]
        raw_ece = svc.evaluate_ece(raw_probs, labels)

        fitted_t = svc.calibrate_temperature(logits, labels)
        self.assertGreater(fitted_t, 1.0)
        cal_probs = [1.0 / (1.0 + math.exp(-x / fitted_t)) for x in logits]
        cal_ece = svc.evaluate_ece(cal_probs, labels)
        self.assertLess(cal_ece, raw_ece)

        player = _sample_player()
        in_dist = _make_candidate("in-dist", horror_level=3.1, puzzle_density=3.4, relevance_label=1)
        ood_room = _make_candidate(
            "ood-noise",
            horror_level=19.0,
            puzzle_density=16.0,
            min_party=25,
            max_party=50,
            duration_minutes=480,
            raw_recall_logit=12.0,
            relevance_label=0,
        )
        report = svc.score_candidates(player, [in_dist, ood_room])
        by_id = svc.by_session(report)
        self.assertFalse(by_id["in-dist"].is_ood)
        self.assertTrue(by_id["ood-noise"].is_ood)
        self.assertEqual(by_id["ood-noise"].reason_code, ReasonCode.OOD_REJECTED.value)
        self.assertEqual(by_id["ood-noise"].calibrated_prob, 0.0)
        self.assertIn("ood-noise", report.ood_rejected_ids)

    def test_party_size_and_horror_tolerance_ranking(self) -> None:
        """Party-size match and horror tolerance alignment beat mismatched rooms."""
        svc = RoomThrillScorerService(temperature=1.2)
        player = _sample_player()
        good = _make_candidate("good-fit", horror_level=3.0, puzzle_density=3.5, min_party=3, max_party=6)
        too_scary = _make_candidate("too-scary", horror_level=5.0, puzzle_density=3.5, min_party=6, max_party=8)
        report = svc.score_candidates(player, [too_scary, good])
        by_id = svc.by_session(report)
        self.assertGreater(by_id["good-fit"].raw_logit, by_id["too-scary"].raw_logit)
        self.assertGreater(by_id["good-fit"].calibrated_prob, by_id["too-scary"].calibrated_prob)

    def test_corrupted_negative_duration_triggers_ood(self) -> None:
        """Degenerate negative duration or invalid party bounds must be rejected as OOD."""
        svc = RoomThrillScorerService()
        player = _sample_player()
        corrupt = _make_candidate("corrupt-dur", min_party=6, max_party=3, duration_minutes=-30)
        report = svc.score_candidates(player, [corrupt])
        self.assertEqual(report.ood_rejected_ids, ("corrupt-dur",))
        self.assertEqual(report.results[0].softmax_weight, 0.0)

    def test_empty_candidates_safe_zero_report(self) -> None:
        """Empty candidate list returns clean zero ECE report without exceptions."""
        svc = RoomThrillScorerService()
        report = svc.score_candidates(_sample_player(), [])
        self.assertEqual(report.results, ())
        self.assertEqual(report.raw_ece, 0.0)
        self.assertEqual(report.calibrated_ece, 0.0)


if __name__ == "__main__":
    unittest.main()
