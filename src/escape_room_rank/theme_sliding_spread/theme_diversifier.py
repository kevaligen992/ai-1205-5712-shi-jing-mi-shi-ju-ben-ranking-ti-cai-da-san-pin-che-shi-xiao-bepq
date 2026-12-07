"""Sliding-window theme diversity, MMR reranking, and empty-set safe NDCG/ILD."""

from __future__ import annotations

import math
from typing import Sequence

from escape_room_rank.core import ReasonCode

from .contracts import DiversifiedItem, DiversityMetrics, ThemeCandidate


def candidate_similarity(left: ThemeCandidate, right: ThemeCandidate) -> float:
    """Compute [0, 1] similarity between two escape rooms across theme, horror, and branch."""
    theme_sim = 1.0 if left.theme == right.theme else 0.0
    horror_sim = max(0.0, 1.0 - abs(left.horror_level - right.horror_level) / 5.0)
    branch_sim = 1.0 if left.branch_id == right.branch_id else 0.0
    return 0.65 * theme_sim + 0.25 * horror_sim + 0.10 * branch_sim


def _max_consecutive_theme_run(themes: Sequence[str]) -> int:
    if not themes:
        return 0
    best = 1
    run = 1
    for idx in range(1, len(themes)):
        if themes[idx] == themes[idx - 1]:
            run += 1
            best = max(best, run)
        else:
            run = 1
    return best


def compute_safe_ndcg_and_ild(
    ordered: Sequence[ThemeCandidate],
    pool: Sequence[ThemeCandidate],
    top_k: int,
) -> DiversityMetrics:
    """Compute NDCG@K and Intra-List Diversity without 0/0 crashes on empty/zero-rel pools."""
    if not pool or not ordered or top_k <= 0:
        return DiversityMetrics(
            ndcg_at_k=0.0,
            ild_score=0.0,
            max_consecutive_same_theme=0,
            unique_themes_count=0,
            status_code=ReasonCode.EMPTY_CANDIDATES.value,
            empty_set_count=1,
        )

    k = min(top_k, len(ordered))
    slice_k = ordered[:k]

    # Pairwise Intra-List Diversity (mean dissimilarity across selected pairs)
    if k < 2:
        ild = 0.0
    else:
        dissim_sum = 0.0
        pairs = 0
        for i in range(k):
            for j in range(i + 1, k):
                dissim_sum += 1.0 - candidate_similarity(slice_k[i], slice_k[j])
                pairs += 1
        ild = dissim_sum / max(pairs, 1)

    themes = [c.theme for c in slice_k]
    max_run = _max_consecutive_theme_run(themes)
    uniq_themes = len(set(themes))

    # Ideal DCG over the candidate pool
    gains_ideal = sorted((max(0, int(c.relevance_label)) for c in pool), reverse=True)[:k]
    idcg = math.fsum(((2 ** g - 1) / math.log2(idx + 2)) for idx, g in enumerate(gains_ideal))

    if idcg <= 0.0:
        return DiversityMetrics(
            ndcg_at_k=0.0,
            ild_score=ild,
            max_consecutive_same_theme=max_run,
            unique_themes_count=uniq_themes,
            status_code=ReasonCode.ZERO_RELEVANCE_SET.value,
            empty_set_count=1,
        )

    dcg = math.fsum(
        ((2 ** max(0, int(c.relevance_label)) - 1) / math.log2(idx + 2))
        for idx, c in enumerate(slice_k)
    )
    ndcg = min(1.0, max(0.0, dcg / idcg))
    return DiversityMetrics(
        ndcg_at_k=ndcg,
        ild_score=ild,
        max_consecutive_same_theme=max_run,
        unique_themes_count=uniq_themes,
        status_code=ReasonCode.OK.value,
        empty_set_count=0,
    )


def mmr_sliding_window_rerank(
    candidates: Sequence[ThemeCandidate],
    spread_window: int = 3,
    mmr_lambda: float = 0.68,
    top_k: int = 10,
) -> tuple[list[DiversifiedItem], list[ThemeCandidate], DiversityMetrics]:
    """Rerank candidates using MMR + sliding-window theme deduplication across 5 escape themes."""
    if not candidates or top_k <= 0:
        empty_metrics = compute_safe_ndcg_and_ild([], [], top_k)
        return [], [], empty_metrics

    remaining = sorted(
        candidates,
        key=lambda c: (-float(c.utility_score), c.session_id),
    )
    k = min(top_k, len(remaining))
    window_span = max(1, int(spread_window))
    lam = min(max(float(mmr_lambda), 0.0), 1.0)

    # Normalize utilities to [0, 1] so MMR lambda balances relevance vs diversity stably
    max_u = max(c.utility_score for c in remaining)
    min_u = min(c.utility_score for c in remaining)
    span_u = max(max_u - min_u, 1e-9)

    selected_cands: list[ThemeCandidate] = []
    selected_items: list[DiversifiedItem] = []

    while remaining and len(selected_cands) < k:
        recent_themes = {c.theme for c in selected_cands[-(window_span - 1):]} if window_span > 1 else set()
        strict_pool = [c for c in remaining if c.theme not in recent_themes]
        active_pool = strict_pool if strict_pool else remaining
        relaxed = len(strict_pool) == 0 and len(recent_themes) > 0

        best_cand: ThemeCandidate | None = None
        best_mmr = -float("inf")

        for cand in active_pool:
            norm_util = (cand.utility_score - min_u) / span_u if max_u > min_u else 1.0
            if not selected_cands:
                max_sim = 0.0
            else:
                max_sim = max(candidate_similarity(cand, prev) for prev in selected_cands)
            mmr = lam * norm_util - (1.0 - lam) * max_sim
            if cand.theme in recent_themes:
                mmr -= 0.45
            if mmr > best_mmr or (
                abs(mmr - best_mmr) < 1e-12 and best_cand is not None and cand.session_id < best_cand.session_id
            ):
                best_mmr = mmr
                best_cand = cand

        assert best_cand is not None
        remaining.remove(best_cand)
        selected_cands.append(best_cand)
        selected_items.append(
            DiversifiedItem(
                rank=len(selected_cands),
                session_id=best_cand.session_id,
                theme=best_cand.theme,
                branch_id=best_cand.branch_id,
                utility_score=best_cand.utility_score,
                mmr_score=best_mmr,
                window_conflict_relaxed=relaxed,
            )
        )

    metrics = compute_safe_ndcg_and_ild(selected_cands, candidates, top_k=k)
    return selected_items, selected_cands, metrics
