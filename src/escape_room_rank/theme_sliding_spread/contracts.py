"""Public contracts for sliding-window theme spread, MMR reranking, and safe metrics."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SUPPORTED_THEMES: tuple[str, ...] = (
    "Horror",
    "Mystery",
    "Mechanism",
    "Emotional",
    "SciFi",
)


@dataclass(frozen=True)
class ThemeCandidate:
    """Candidate session entering diversity-aware MMR sliding-window reranker."""

    session_id: str
    room_id: str
    title: str
    theme: str
    branch_id: str
    horror_level: float
    utility_score: float
    relevance_label: int = 0
    tags: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class DiversifiedItem:
    """Ranked item emitted by MMR sliding-window diversifier."""

    rank: int
    session_id: str
    theme: str
    branch_id: str
    utility_score: float
    mmr_score: float
    window_conflict_relaxed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "session_id": self.session_id,
            "theme": self.theme,
            "branch_id": self.branch_id,
            "utility_score": round(self.utility_score, 6),
            "mmr_score": round(self.mmr_score, 6),
            "window_conflict_relaxed": self.window_conflict_relaxed,
        }


@dataclass(frozen=True)
class DiversityMetrics:
    """Safe NDCG@K and Intra-List Diversity metrics handling empty/zero-rel sets."""

    ndcg_at_k: float
    ild_score: float
    max_consecutive_same_theme: int
    unique_themes_count: int
    status_code: str
    empty_set_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "ndcg_at_k": round(self.ndcg_at_k, 6),
            "ild_score": round(self.ild_score, 6),
            "max_consecutive_same_theme": self.max_consecutive_same_theme,
            "unique_themes_count": self.unique_themes_count,
            "status_code": self.status_code,
            "empty_set_count": self.empty_set_count,
        }


@dataclass(frozen=True)
class ThemeSpreadPlan:
    """Output plan from theme sliding-window reranking."""

    edition_id: str
    config_hash: str
    spread_window: int
    mmr_lambda: float
    selected: tuple[DiversifiedItem, ...]
    metrics: DiversityMetrics
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "spread_window": self.spread_window,
            "mmr_lambda": self.mmr_lambda,
            "selected": [item.to_dict() for item in self.selected],
            "metrics": self.metrics.to_dict(),
            "cache_hit": self.cache_hit,
        }
