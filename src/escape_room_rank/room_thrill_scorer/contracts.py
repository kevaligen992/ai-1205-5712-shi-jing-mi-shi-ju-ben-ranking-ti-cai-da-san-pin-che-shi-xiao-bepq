"""Public contracts for escape room thrill scoring, calibration, and OOD gating."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PlayerProfile:
    """Weekend player group profile and horror/difficulty preferences."""

    player_id: str
    party_size: int
    horror_tolerance: float
    preferred_puzzle_density: float
    preferred_themes: tuple[str, ...] = ()
    recent_played_rooms: tuple[str, ...] = ()
    preferred_branch: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "player_id": self.player_id,
            "party_size": self.party_size,
            "horror_tolerance": self.horror_tolerance,
            "preferred_puzzle_density": self.preferred_puzzle_density,
            "preferred_themes": list(self.preferred_themes),
            "recent_played_rooms": list(self.recent_played_rooms),
            "preferred_branch": self.preferred_branch,
        }


@dataclass(frozen=True)
class EscapeRoomCandidate:
    """Candidate weekend escape room session with operational and feature metadata."""

    session_id: str
    room_id: str
    title: str
    theme: str
    branch_id: str
    gm_id: str
    horror_level: float
    puzzle_density: float
    min_party: int
    max_party: int
    duration_minutes: int
    current_players: int
    open_ts: int
    kickoff_ts: int
    base_rating: float = 4.5
    raw_recall_logit: float | None = None
    display_position: int = 1
    historical_ctr: float = 0.12
    exposure_count_24h: int = 0
    hours_since_last_exposure: float = 24.0
    is_maintenance: bool = False
    has_gm_assigned: bool = True
    is_vip_locked: bool = False
    is_early_bird: bool = False
    relevance_label: int = 0
    tags: tuple[str, ...] = field(default_factory=tuple)

    def seats_remaining(self) -> int:
        return max(0, self.max_party - self.current_players)


@dataclass(frozen=True)
class ThrillScoreResult:
    """Scored and calibrated candidate output with OOD diagnostic status."""

    session_id: str
    raw_logit: float
    calibrated_prob: float
    softmax_weight: float
    ood_distance: float
    ood_energy: float
    is_ood: bool
    reason_code: str
    feature_breakdown: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "raw_logit": round(self.raw_logit, 6),
            "calibrated_prob": round(self.calibrated_prob, 6),
            "softmax_weight": round(self.softmax_weight, 6),
            "ood_distance": round(self.ood_distance, 6),
            "ood_energy": round(self.ood_energy, 6),
            "is_ood": self.is_ood,
            "reason_code": self.reason_code,
            "feature_breakdown": {k: round(v, 4) for k, v in self.feature_breakdown.items()},
        }


@dataclass(frozen=True)
class CalibrationReport:
    """Summary of temperature calibration and OOD filtering across a batch."""

    temperature: float
    raw_ece: float
    calibrated_ece: float
    ood_rejected_ids: tuple[str, ...]
    results: tuple[ThrillScoreResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": round(self.temperature, 4),
            "raw_ece": round(self.raw_ece, 6),
            "calibrated_ece": round(self.calibrated_ece, 6),
            "ood_rejected_ids": list(self.ood_rejected_ids),
            "results": [r.to_dict() for r in self.results],
        }
