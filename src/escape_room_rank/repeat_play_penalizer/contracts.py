"""Public contracts for exposure fatigue decay and IPS position-debiased channel fusion."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ChannelSignalCandidate:
    """Multi-channel candidate scores and exposure history for one escape session."""

    session_id: str
    room_id: str
    thrill_signal: float
    carpool_signal: float
    historical_ctr: float
    display_position: int
    exposure_count_24h: int
    hours_since_last_exposure: float
    already_played: bool = False


@dataclass(frozen=True)
class DebiasedScoreResult:
    """Fused utility after Z-score channel calibration, IPS debiasing, and repeat decay."""

    session_id: str
    z_thrill: float
    z_carpool: float
    z_ips_ctr: float
    propensity_weight: float
    fatigue_penalty: float
    fused_utility: float
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "z_thrill": round(self.z_thrill, 6),
            "z_carpool": round(self.z_carpool, 6),
            "z_ips_ctr": round(self.z_ips_ctr, 6),
            "propensity_weight": round(self.propensity_weight, 6),
            "fatigue_penalty": round(self.fatigue_penalty, 6),
            "fused_utility": round(self.fused_utility, 6),
            "reason_code": self.reason_code,
        }


@dataclass(frozen=True)
class ChannelFusionSummary:
    """Batch summary of fused utilities and fatigue suppression statistics."""

    suppressed_count: int
    mean_propensity_weight: float
    effective_sample_size: float
    clipped_position_count: int
    results: tuple[DebiasedScoreResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "suppressed_count": self.suppressed_count,
            "mean_propensity_weight": round(self.mean_propensity_weight, 6),
            "effective_sample_size": round(self.effective_sample_size, 4),
            "clipped_position_count": self.clipped_position_count,
            "results": [r.to_dict() for r in self.results],
        }
