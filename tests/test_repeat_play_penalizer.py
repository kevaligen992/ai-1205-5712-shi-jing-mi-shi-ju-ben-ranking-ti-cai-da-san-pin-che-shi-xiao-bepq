"""Unit tests for repeat_play_penalizer ( IPS debiasing & scale invariance)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from escape_room_rank.core import ReasonCode
from escape_room_rank.repeat_play_penalizer import (
    ChannelSignalCandidate,
    RepeatPlayPenalizerService,
)


class TestRepeatPlayPenalizer(unittest.TestCase):
    def test_ips_debiasing_and_scale_invariant_fusion(self) -> None:
        """Multiplying a raw channel by 100x does not distort Z-score fused ranking."""
        svc = RepeatPlayPenalizerService(half_life_hours=36.0, ips_clip_min=0.12)
        base = [
            ChannelSignalCandidate("s1", "r1", 0.85, 1.0, 0.20, display_position=1, exposure_count_24h=0, hours_since_last_exposure=48.0),
            ChannelSignalCandidate("s2", "r2", 0.72, 2.2, 0.18, display_position=8, exposure_count_24h=0, hours_since_last_exposure=48.0),
            ChannelSignalCandidate("s3", "r3", 0.45, 0.2, 0.10, display_position=2, exposure_count_24h=0, hours_since_last_exposure=48.0),
        ]
        scaled = [
            ChannelSignalCandidate("s1", "r1", 0.85, 100.0, 0.20, display_position=1, exposure_count_24h=0, hours_since_last_exposure=48.0),
            ChannelSignalCandidate("s2", "r2", 0.72, 220.0, 0.18, display_position=8, exposure_count_24h=0, hours_since_last_exposure=48.0),
            ChannelSignalCandidate("s3", "r3", 0.45, 20.0, 0.10, display_position=2, exposure_count_24h=0, hours_since_last_exposure=48.0),
        ]

        res_base = svc.fuse_channels(base)
        res_scaled = svc.fuse_channels(scaled)

        for r1, r2 in zip(res_base.results, res_scaled.results):
            self.assertAlmostEqual(r1.fused_utility, r2.fused_utility, places=6)

        order_base = [r.session_id for r in sorted(res_base.results, key=lambda x: -x.fused_utility)]
        order_scaled = [r.session_id for r in sorted(res_scaled.results, key=lambda x: -x.fused_utility)]
        self.assertEqual(order_base, order_scaled)

    def test_ips_lifts_deep_position_high_ctr_tail_room(self) -> None:
        """Tail room at position 9 with strong CTR gets larger IPS weight than pos 1."""
        svc = RepeatPlayPenalizerService(ips_clip_min=0.12)
        cands = [
            ChannelSignalCandidate("top-pos1", "r1", 0.7, 0.5, 0.16, display_position=1, exposure_count_24h=0, hours_since_last_exposure=24.0),
            ChannelSignalCandidate("tail-pos9", "r2", 0.7, 0.5, 0.15, display_position=9, exposure_count_24h=0, hours_since_last_exposure=24.0),
        ]
        summary = svc.fuse_channels(cands)
        by_id = svc.by_session(summary)
        self.assertGreater(by_id["tail-pos9"].propensity_weight, by_id["top-pos1"].propensity_weight)
        self.assertGreater(by_id["tail-pos9"].fused_utility, by_id["top-pos1"].fused_utility)

    def test_already_played_room_receives_repeat_penalty(self) -> None:
        """Recently played rooms receive steep penalty and REPEAT_FATIGUE_SUPPRESSED code."""
        svc = RepeatPlayPenalizerService()
        cands = [
            ChannelSignalCandidate("fresh", "r-new", 0.8, 1.0, 0.15, display_position=3, exposure_count_24h=0, hours_since_last_exposure=48.0, already_played=False),
            ChannelSignalCandidate("played", "r-old", 0.8, 1.0, 0.15, display_position=3, exposure_count_24h=0, hours_since_last_exposure=48.0, already_played=True),
        ]
        summary = svc.fuse_channels(cands)
        by_id = svc.by_session(summary)
        self.assertEqual(summary.suppressed_count, 1)
        self.assertEqual(by_id["played"].reason_code, ReasonCode.REPEAT_FATIGUE_SUPPRESSED.value)
        self.assertLess(by_id["played"].fused_utility, by_id["fresh"].fused_utility)

    def test_exposure_fatigue_decays_over_time(self) -> None:
        """Exposure penalty decays monotonically as hours_since_last increases."""
        svc = RepeatPlayPenalizerService(half_life_hours=24.0)
        pen_2h = svc.fatigue_score(exposure_count_24h=5, hours_since_last=2.0)
        pen_24h = svc.fatigue_score(exposure_count_24h=5, hours_since_last=24.0)
        pen_72h = svc.fatigue_score(exposure_count_24h=5, hours_since_last=72.0)
        self.assertGreater(pen_2h, pen_24h)
        self.assertGreater(pen_24h, pen_72h)

    def test_ips_propensity_respects_clip_floor(self) -> None:
        """Propensity never drops below ips_clip_min even at extreme rank positions."""
        svc = RepeatPlayPenalizerService(ips_clip_min=0.15)
        self.assertAlmostEqual(svc.propensity_at(1), 1.0, places=6)
        self.assertAlmostEqual(svc.propensity_at(500), 0.15, places=6)
        cands = [
            ChannelSignalCandidate("a", "r1", 0.7, 1.0, 0.2, display_position=1, exposure_count_24h=0, hours_since_last_exposure=24.0),
            ChannelSignalCandidate("b", "r2", 0.7, 1.0, 0.2, display_position=500, exposure_count_24h=0, hours_since_last_exposure=24.0),
        ]
        summary = svc.fuse_channels(cands)
        self.assertEqual(summary.clipped_position_count, 1)
        self.assertGreater(summary.effective_sample_size, 1.0)

    def test_empty_channel_list_safe_summary(self) -> None:
        """Empty input yields zero suppressed count and zero mean propensity."""
        svc = RepeatPlayPenalizerService()
        summary = svc.fuse_channels([])
        self.assertEqual(summary.suppressed_count, 0)
        self.assertEqual(summary.mean_propensity_weight, 0.0)
        self.assertEqual(summary.results, ())


if __name__ == "__main__":
    unittest.main()
