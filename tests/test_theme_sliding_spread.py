"""Unit tests for theme_sliding_spread (, , MMR sliding-window)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from escape_room_rank.core import ReasonCode
from escape_room_rank.theme_sliding_spread import (
    SUPPORTED_THEMES,
    ThemeCandidate,
    ThemeSlidingSpreadService,
)


def _cand(
    session_id: str,
    theme: str,
    utility_score: float,
    branch_id: str = "branch_jing_an",
    horror_level: float = 2.0,
    rel: int = 1,
) -> ThemeCandidate:
    return ThemeCandidate(
        session_id=session_id,
        room_id=f"rm-{session_id}",
        title=f"Title {session_id}",
        theme=theme,
        branch_id=branch_id,
        horror_level=horror_level,
        utility_score=utility_score,
        relevance_label=rel,
    )


class TestThemeSlidingSpread(unittest.TestCase):
    def test_empty_and_zero_relevance_metrics_safe(self) -> None:
        """Empty pools and zero-relevance candidate sets return safe codes without 0/0 errors."""
        svc = ThemeSlidingSpreadService(edition_id="e1", config_hash="h1")

        empty_plan = svc.rerank([])
        self.assertEqual(empty_plan.selected, ())
        self.assertEqual(empty_plan.metrics.ndcg_at_k, 0.0)
        self.assertEqual(empty_plan.metrics.ild_score, 0.0)
        self.assertEqual(empty_plan.metrics.status_code, ReasonCode.EMPTY_CANDIDATES.value)
        self.assertEqual(empty_plan.metrics.empty_set_count, 1)

        zero_rel_pool = [
            _cand("z1", "Horror", 0.9, rel=0),
            _cand("z2", "Mystery", 0.8, rel=0),
        ]
        zero_plan = svc.rerank(zero_rel_pool)
        self.assertEqual(len(zero_plan.selected), 2)
        self.assertEqual(zero_plan.metrics.ndcg_at_k, 0.0)
        self.assertGreater(zero_plan.metrics.ild_score, 0.0)
        self.assertEqual(zero_plan.metrics.status_code, ReasonCode.ZERO_RELEVANCE_SET.value)

    def test_sliding_window_prevents_consecutive_horror_clumping(self) -> None:
        """Sliding window=3 spreads Horror rooms instead of stacking 3 Horror items at top."""
        svc = ThemeSlidingSpreadService(edition_id="e1", config_hash="h1", spread_window=3, mmr_lambda=0.65, top_k=5)
        pool = [
            _cand("h1", "Horror", 3.0, horror_level=4.0, rel=3),
            _cand("h2", "Horror", 2.9, horror_level=4.1, rel=2),
            _cand("h3", "Horror", 2.8, horror_level=3.9, rel=2),
            _cand("m1", "Mystery", 2.5, horror_level=1.5, rel=3),
            _cand("s1", "SciFi", 2.4, horror_level=2.0, rel=2),
            _cand("k1", "Mechanism", 2.2, horror_level=1.2, rel=2),
        ]
        plan = svc.rerank(pool)
        themes = [item.theme for item in plan.selected]
        self.assertEqual(themes[0], "Horror")
        self.assertNotEqual(themes[1], "Horror")
        self.assertNotEqual(themes[2], "Horror")
        self.assertEqual(plan.metrics.max_consecutive_same_theme, 1)
        self.assertGreaterEqual(plan.metrics.unique_themes_count, 3)

    def test_permutation_invariance_on_input_order(self) -> None:
        """Shuffling candidate list order yields identical deterministic MMR reranking."""
        svc = ThemeSlidingSpreadService(edition_id="e1", config_hash="h1", spread_window=3, mmr_lambda=0.68, top_k=5)
        pool = [
            _cand("s-1", "Horror", 2.1, rel=2),
            _cand("s-2", "Mystery", 1.9, rel=3),
            _cand("s-3", "Mechanism", 1.7, rel=2),
            _cand("s-4", "Emotional", 1.5, rel=1),
            _cand("s-5", "SciFi", 1.3, rel=2),
        ]
        p1 = svc.rerank(pool)
        p2 = svc.rerank(list(reversed(pool)))
        self.assertEqual([i.session_id for i in p1.selected], [i.session_id for i in p2.selected])

    def test_window_relaxation_when_single_theme_only(self) -> None:
        """If only one theme exists, diversifier relaxes window cleanly and flags relaxation."""
        svc = ThemeSlidingSpreadService(edition_id="e1", config_hash="h1", spread_window=3, top_k=3)
        pool = [
            _cand("only-1", "Mechanism", 2.0, rel=2),
            _cand("only-2", "Mechanism", 1.8, rel=2),
            _cand("only-3", "Mechanism", 1.6, rel=1),
        ]
        plan = svc.rerank(pool)
        self.assertEqual(len(plan.selected), 3)
        self.assertFalse(plan.selected[0].window_conflict_relaxed)
        self.assertTrue(plan.selected[1].window_conflict_relaxed)

    def test_all_five_themes_covered_with_high_ild(self) -> None:
        """All 5 domain themes appear in top-5 when utility scores are competitive."""
        svc = ThemeSlidingSpreadService(edition_id="e1", config_hash="h1", spread_window=5, mmr_lambda=0.6, top_k=5)
        pool = [_cand(f"t-{idx}", theme, 2.0 - 0.05 * idx, rel=2) for idx, theme in enumerate(SUPPORTED_THEMES)]
        plan = svc.rerank(pool)
        self.assertEqual(plan.metrics.unique_themes_count, 5)
        self.assertGreater(plan.metrics.ild_score, 0.5)
        self.assertAlmostEqual(plan.metrics.ndcg_at_k, 1.0, places=6)

    def test_policy_sync_invalidates_theme_spread_cache(self) -> None:
        """Updating spread_window/hash clears ThemeSlidingSpreadService cache."""
        svc = ThemeSlidingSpreadService(edition_id="e1", config_hash="h1", spread_window=2, top_k=4)
        pool = [
            _cand("a1", "Horror", 2.5, rel=3),
            _cand("a2", "Horror", 2.4, rel=2),
            _cand("b1", "Mystery", 2.0, rel=2),
            _cand("c1", "SciFi", 1.9, rel=2),
        ]
        p1 = svc.rerank(pool)
        p2 = svc.rerank(pool)
        self.assertFalse(p1.cache_hit)
        self.assertTrue(p2.cache_hit)
        self.assertTrue(svc.sync_policy("e2", "h2", spread_window=4, mmr_lambda=0.55, top_k=4))
        self.assertEqual(svc.cache_size(), 0)
        p3 = svc.rerank(pool)
        self.assertFalse(p3.cache_hit)


if __name__ == "__main__":
    unittest.main()
