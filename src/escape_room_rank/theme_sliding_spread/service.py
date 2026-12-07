"""Public facade service for theme sliding-window spread with version-keyed cache."""

from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from escape_room_rank.core import canonical_hash

from .contracts import DiversityMetrics, ThemeCandidate, ThemeSpreadPlan
from .theme_diversifier import compute_safe_ndcg_and_ild, mmr_sliding_window_rerank


class ThemeSlidingSpreadService:
    """Applies MMR + sliding-window theme spread with (edition_id, config_hash) cache."""

    def __init__(
        self,
        edition_id: str = "default",
        config_hash: str = "0000000000000000",
        spread_window: int = 3,
        mmr_lambda: float = 0.68,
        top_k: int = 10,
    ) -> None:
        self._edition_id = edition_id
        self._config_hash = config_hash
        self._spread_window = spread_window
        self._mmr_lambda = mmr_lambda
        self._top_k = top_k
        self._cache: dict[tuple[str, str, str], ThemeSpreadPlan] = {}
        self.invalidation_count = 0

    @property
    def policy_stamp(self) -> tuple[str, str]:
        return (self._edition_id, self._config_hash)

    def sync_policy(
        self,
        edition_id: str,
        config_hash: str,
        spread_window: int,
        mmr_lambda: float,
        top_k: int,
    ) -> bool:
        """Invalidate theme spread cache whenever edition_id or config_hash changes."""
        changed = (edition_id != self._edition_id) or (config_hash != self._config_hash)
        self._edition_id = edition_id
        self._config_hash = config_hash
        self._spread_window = spread_window
        self._mmr_lambda = mmr_lambda
        self._top_k = top_k
        if changed:
            self._cache.clear()
            self.invalidation_count += 1
        return changed

    def rerank(
        self,
        candidates: Sequence[ThemeCandidate],
        top_k: int | None = None,
    ) -> ThemeSpreadPlan:
        k = self._top_k if top_k is None else top_k
        sig = canonical_hash(
            {
                "k": k,
                "items": [
                    (c.session_id, c.theme, round(c.utility_score, 6), c.relevance_label)
                    for c in candidates
                ],
            }
        )
        key = (self._edition_id, self._config_hash, sig)
        cached = self._cache.get(key)
        if cached is not None:
            return replace(cached, cache_hit=True)

        items, _, metrics = mmr_sliding_window_rerank(
            candidates=candidates,
            spread_window=self._spread_window,
            mmr_lambda=self._mmr_lambda,
            top_k=k,
        )
        plan = ThemeSpreadPlan(
            edition_id=self._edition_id,
            config_hash=self._config_hash,
            spread_window=self._spread_window,
            mmr_lambda=self._mmr_lambda,
            selected=tuple(items),
            metrics=metrics,
            cache_hit=False,
        )
        self._cache[key] = plan
        return plan

    def evaluate_metrics(
        self,
        ordered: Sequence[ThemeCandidate],
        pool: Sequence[ThemeCandidate],
        top_k: int | None = None,
    ) -> DiversityMetrics:
        return compute_safe_ndcg_and_ild(ordered, pool, top_k=self._top_k if top_k is None else top_k)

    def cache_size(self) -> int:
        return len(self._cache)
