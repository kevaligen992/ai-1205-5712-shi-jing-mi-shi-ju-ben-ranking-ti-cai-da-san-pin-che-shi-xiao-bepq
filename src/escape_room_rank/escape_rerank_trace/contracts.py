"""Public contracts for reranking audit traces and counterfactual ablation diffs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AblationDelta:
    """Comparison between raw uncalibrated score order and final constrained rerank order."""

    raw_ndcg_at_k: float
    reranked_ndcg_at_k: float
    raw_ild: float
    reranked_ild: float
    carpool_urgent_promoted: int
    ood_rejected_count: int
    fatigue_suppressed_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_ndcg_at_k": round(self.raw_ndcg_at_k, 6),
            "reranked_ndcg_at_k": round(self.reranked_ndcg_at_k, 6),
            "ndcg_delta": round(self.reranked_ndcg_at_k - self.raw_ndcg_at_k, 6),
            "raw_ild": round(self.raw_ild, 6),
            "reranked_ild": round(self.reranked_ild, 6),
            "ild_delta": round(self.reranked_ild - self.raw_ild, 6),
            "carpool_urgent_promoted": self.carpool_urgent_promoted,
            "ood_rejected_count": self.ood_rejected_count,
            "fatigue_suppressed_count": self.fatigue_suppressed_count,
        }


@dataclass(frozen=True)
class RerankTraceEntry:
    """Immutable audit receipt persisted after one end-to-end weekend escape ranking."""

    trace_id: str
    request_id: str
    edition_id: str
    config_hash: str
    player_id: str
    candidate_count: int
    selected_count: int
    ndcg_at_k: float
    ild_score: float
    invalidated_caches: tuple[str, ...]
    ranked_session_ids: tuple[str, ...]
    reason_histogram: dict[str, int] = field(default_factory=dict)
    ablation: AblationDelta | None = None
    created_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "request_id": self.request_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "player_id": self.player_id,
            "candidate_count": self.candidate_count,
            "selected_count": self.selected_count,
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "ild_score": round(self.ild_score, 6),
            "invalidated_caches": list(self.invalidated_caches),
            "ranked_session_ids": list(self.ranked_session_ids),
            "reason_histogram": dict(self.reason_histogram),
            "ablation": self.ablation.to_dict() if self.ablation else None,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class TraceQuerySummary:
    """Aggregated summary across stored rerank trace entries."""

    total_traces: int
    mean_ndcg: float
    mean_ild: float
    total_ood_rejected: int
    total_cache_invalidations: int
    entries: tuple[RerankTraceEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_traces": self.total_traces,
            "mean_ndcg": round(self.mean_ndcg, 6),
            "mean_ild": round(self.mean_ild, 6),
            "total_ood_rejected": self.total_ood_rejected,
            "total_cache_invalidations": self.total_cache_invalidations,
            "entries": [e.to_dict() for e in self.entries],
        }
