"""Public facade service for exposure fatigue penalty and IPS position debiasing."""

from __future__ import annotations

from typing import Sequence

from .contracts import ChannelFusionSummary, ChannelSignalCandidate, DebiasedScoreResult
from .fatigue_debiase import compute_fatigue_penalty, debias_and_fuse_signals, position_propensity


class RepeatPlayPenalizerService:
    """Applies IPS position debiasing, Z-score channel calibration, and repeat fatigue decay."""

    def __init__(
        self,
        half_life_hours: float = 36.0,
        ips_clip_min: float = 0.12,
        channel_weights: tuple[float, float, float] = (0.50, 0.30, 0.20),
    ) -> None:
        self.half_life_hours = half_life_hours
        self.ips_clip_min = ips_clip_min
        self.channel_weights = channel_weights

    def update_params(self, half_life_hours: float, ips_clip_min: float) -> None:
        self.half_life_hours = half_life_hours
        self.ips_clip_min = ips_clip_min

    def fuse_channels(self, candidates: Sequence[ChannelSignalCandidate]) -> ChannelFusionSummary:
        results, suppressed, mean_prop, ess, clipped = debias_and_fuse_signals(
            candidates=candidates,
            half_life_hours=self.half_life_hours,
            ips_clip_min=self.ips_clip_min,
            channel_weights=self.channel_weights,
        )
        return ChannelFusionSummary(
            suppressed_count=suppressed,
            mean_propensity_weight=mean_prop,
            effective_sample_size=ess,
            clipped_position_count=clipped,
            results=tuple(results),
        )

    def estimate_ess(self, candidates: Sequence[ChannelSignalCandidate]) -> float:
        weights = [1.0 / self.propensity_at(c.display_position) for c in candidates]
        if not weights:
            return 0.0
        s1 = sum(weights)
        s2 = sum(w * w for w in weights)
        return (s1 * s1) / s2 if s2 > 0 else 0.0

    def propensity_at(self, display_position: int) -> float:
        return position_propensity(display_position, clip_min=self.ips_clip_min)

    def fatigue_score(
        self,
        exposure_count_24h: int,
        hours_since_last: float,
        already_played: bool = False,
    ) -> float:
        return compute_fatigue_penalty(
            exposure_count_24h=exposure_count_24h,
            hours_since_last=hours_since_last,
            half_life_hours=self.half_life_hours,
            already_played=already_played,
        )

    def by_session(self, summary: ChannelFusionSummary) -> dict[str, DebiasedScoreResult]:
        return {item.session_id: item for item in summary.results}
