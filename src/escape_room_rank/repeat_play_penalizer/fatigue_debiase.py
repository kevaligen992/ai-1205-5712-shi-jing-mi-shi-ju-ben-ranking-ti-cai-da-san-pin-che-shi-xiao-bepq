"""Z-score multi-channel calibration, IPS position debiasing, and exposure fatigue decay."""

from __future__ import annotations

import math
from typing import Sequence

from escape_room_rank.core import ReasonCode

from .contracts import ChannelSignalCandidate, DebiasedScoreResult


def position_propensity(display_position: int, clip_min: float = 0.12) -> float:
    """Compute examination propensity P(examine | pos) clipped below at clip_min."""
    pos = max(1, int(display_position))
    raw_prop = 1.0 / (pos ** 0.72)
    return max(float(clip_min), min(1.0, raw_prop))


def zscore_normalize(values: Sequence[float]) -> list[float]:
    """Scale-invariant Welford-centered Z-score normalization for heterogeneous channels."""
    n = len(values)
    if n == 0:
        return []
    mean = math.fsum(values) / n
    var = math.fsum((v - mean) ** 2 for v in values) / n
    std = math.sqrt(var)
    if std <= 1e-12:
        return [0.0 for _ in values]
    return [(v - mean) / std for v in values]


def compute_fatigue_penalty(
    exposure_count_24h: int,
    hours_since_last: float,
    half_life_hours: float = 36.0,
    already_played: bool = False,
) -> float:
    """Compute exposure fatigue and repeat-play suppression penalty."""
    if exposure_count_24h <= 0 and not already_played:
        return 0.0
    hl = max(1.0, float(half_life_hours))
    hrs = max(0.0, float(hours_since_last))
    recency_decay = math.exp(-math.log(2.0) * (hrs / hl))
    exposure_term = 0.28 * math.log1p(max(0, exposure_count_24h)) * recency_decay
    repeat_term = 2.4 if already_played else 0.0
    return exposure_term + repeat_term


def compute_effective_sample_size(weights: Sequence[float]) -> float:
    """Compute Kish effective sample size (sum w)^2 / sum(w^2) for IPS variance diagnostics."""
    if not weights:
        return 0.0
    s1 = math.fsum(weights)
    s2 = math.fsum(w * w for w in weights)
    if s2 <= 1e-12:
        return 0.0
    return (s1 * s1) / s2


def debias_and_fuse_signals(
    candidates: Sequence[ChannelSignalCandidate],
    half_life_hours: float = 36.0,
    ips_clip_min: float = 0.12,
    channel_weights: tuple[float, float, float] = (0.50, 0.30, 0.20),
) -> tuple[list[DebiasedScoreResult], int, float, float, int]:
    """Normalize heterogeneous channels via Z-score, apply IPS debiasing, and penalize fatigue."""
    if not candidates:
        return [], 0, 0.0, 0.0, 0

    thrill_raw = [float(c.thrill_signal) for c in candidates]
    carpool_raw = [float(c.carpool_signal) for c in candidates]

    propensities = [position_propensity(c.display_position, clip_min=ips_clip_min) for c in candidates]
    clipped_count = sum(1 for p in propensities if abs(p - float(ips_clip_min)) <= 1e-12)
    ips_weights = [1.0 / p for p in propensities]
    ips_ctrs = [max(0.0, float(c.historical_ctr)) * w for c, w in zip(candidates, ips_weights)]

    z_thrill = zscore_normalize(thrill_raw)
    z_carpool = zscore_normalize(carpool_raw)
    z_ips = zscore_normalize(ips_ctrs)

    w_t, w_c, w_i = channel_weights
    w_sum = max(abs(w_t) + abs(w_c) + abs(w_i), 1e-9)
    nw_t, nw_c, nw_i = w_t / w_sum, w_c / w_sum, w_i / w_sum
    suppressed_count = 0
    results: list[DebiasedScoreResult] = []

    for idx, cand in enumerate(candidates):
        fatigue = compute_fatigue_penalty(
            exposure_count_24h=cand.exposure_count_24h,
            hours_since_last=cand.hours_since_last_exposure,
            half_life_hours=half_life_hours,
            already_played=cand.already_played,
        )
        fused = (nw_t * z_thrill[idx]) + (nw_c * z_carpool[idx]) + (nw_i * z_ips[idx]) - fatigue
        is_suppressed = cand.already_played or fatigue >= 0.45
        if is_suppressed:
            suppressed_count += 1
        reason = ReasonCode.REPEAT_FATIGUE_SUPPRESSED.value if is_suppressed else ReasonCode.OK.value
        results.append(
            DebiasedScoreResult(
                session_id=cand.session_id,
                z_thrill=z_thrill[idx],
                z_carpool=z_carpool[idx],
                z_ips_ctr=z_ips[idx],
                propensity_weight=ips_weights[idx],
                fatigue_penalty=fatigue,
                fused_utility=fused,
                reason_code=reason,
            )
        )

    mean_prop = math.fsum(ips_weights) / len(ips_weights)
    ess = compute_effective_sample_size(ips_weights)
    return results, suppressed_count, mean_prop, ess, clipped_count
