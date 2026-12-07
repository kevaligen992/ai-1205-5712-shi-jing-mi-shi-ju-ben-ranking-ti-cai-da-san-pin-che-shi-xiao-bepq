"""Stabilized softmax, temperature calibration, and OOD room feature rejection."""

from __future__ import annotations

import math
from typing import Sequence

from escape_room_rank.core import ReasonCode

from .contracts import EscapeRoomCandidate, PlayerProfile, ThrillScoreResult

# In-distribution feature centroids and diagonal standard deviations for standard rooms
_FEATURE_STATS: dict[str, tuple[float, float]] = {
    "horror_level": (2.5, 1.35),
    "puzzle_density": (2.8, 1.25),
    "max_party": (6.2, 1.85),
    "duration_minutes": (90.0, 26.0),
    "base_rating": (4.4, 0.45),
}


def log_sum_exp(logits: Sequence[float]) -> float:
    """Compute numerically stable log(sum(exp(x))) avoiding overflow/underflow."""
    if not logits:
        return 0.0
    finite = [float(x) for x in logits if math.isfinite(x)]
    if not finite:
        return 0.0
    m = max(finite)
    acc = math.fsum(math.exp(x - m) for x in finite)
    return m + math.log(max(acc, 1e-300))


def stabilized_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Compute max-shifted temperature-scaled softmax without NaN/Inf on +-500 logits."""
    if not logits:
        return []
    temp = max(float(temperature), 1e-6)
    scaled = [float(x) / temp if math.isfinite(x) else -1e9 for x in logits]
    m = max(scaled)
    exps = [math.exp(max(x - m, -700.0)) for x in scaled]
    denom = math.fsum(exps)
    if denom <= 0.0 or not math.isfinite(denom):
        uniform = 1.0 / len(logits)
        return [uniform for _ in logits]
    return [val / denom for val in exps]


def stable_sigmoid(logit: float) -> float:
    """Numerically stable logistic sigmoid avoiding exp overflow on large negative logits."""
    if not math.isfinite(logit):
        return 0.0
    if logit >= 0.0:
        z = math.exp(-min(logit, 700.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(logit, -700.0))
    return z / (1.0 + z)


def compute_ece(probs: Sequence[float], labels: Sequence[int], num_bins: int = 5) -> float:
    """Compute Expected Calibration Error across equal-width probability bins."""
    if not probs or len(probs) != len(labels):
        return 0.0
    n = len(probs)
    ece = 0.0
    for b in range(num_bins):
        low = b / num_bins
        high = (b + 1) / num_bins
        indices = [
            idx
            for idx, p in enumerate(probs)
            if (low <= p < high) or (b == num_bins - 1 and p == 1.0)
        ]
        if not indices:
            continue
        avg_conf = math.fsum(probs[i] for i in indices) / len(indices)
        avg_acc = math.fsum(1.0 if labels[i] > 0 else 0.0 for i in indices) / len(indices)
        ece += (len(indices) / n) * abs(avg_acc - avg_conf)
    return ece


def fit_temperature(logits: Sequence[float], labels: Sequence[int]) -> float:
    """Grid-search optimal scalar temperature minimizing binary NLL on validation logits."""
    if not logits or len(logits) != len(labels):
        return 1.0
    best_temp = 1.0
    best_nll = float("inf")
    for step in range(5, 41):
        temp = step * 0.1
        nll = 0.0
        for logit, y in zip(logits, labels):
            p = min(max(stable_sigmoid(logit / temp), 1e-12), 1.0 - 1e-12)
            target = 1.0 if y > 0 else 0.0
            nll -= target * math.log(p) + (1.0 - target) * math.log(1.0 - p)
        if nll < best_nll:
            best_nll = nll
            best_temp = temp
    return round(best_temp, 4)


def compute_ood_distance(candidate: EscapeRoomCandidate) -> float:
    """Compute diagonal standardized distance from in-distribution escape room manifold."""
    checks = {
        "horror_level": candidate.horror_level,
        "puzzle_density": candidate.puzzle_density,
        "max_party": float(candidate.max_party),
        "duration_minutes": float(candidate.duration_minutes),
        "base_rating": candidate.base_rating,
    }
    sq_sum = 0.0
    for name, val in checks.items():
        if not math.isfinite(val):
            return 99.0
        mean, std = _FEATURE_STATS[name]
        z = (val - mean) / std
        sq_sum += z * z
    # Hard domain bounds check for corrupted negative/zero party sizes or extreme durations
    if candidate.min_party < 1 or candidate.max_party < candidate.min_party or candidate.duration_minutes <= 0:
        return max(math.sqrt(sq_sum / len(checks)), 12.0)
    return math.sqrt(sq_sum / len(checks))


def compute_room_match_logit(
    player: PlayerProfile,
    candidate: EscapeRoomCandidate,
    theme_weights: dict[str, float] | None = None,
) -> tuple[float, dict[str, float]]:
    """Compute raw preference logit combining horror tolerance, party fit, puzzle fit, and theme affinity."""
    if candidate.raw_recall_logit is not None and math.isfinite(candidate.raw_recall_logit):
        base = float(candidate.raw_recall_logit)
        return base, {"raw_recall_logit": base}

    horror_gap = abs(candidate.horror_level - player.horror_tolerance)
    horror_term = 1.6 - 0.85 * horror_gap
    if candidate.horror_level > player.horror_tolerance + 1.5:
        horror_term -= 1.2 * (candidate.horror_level - player.horror_tolerance - 1.5)

    puzzle_gap = abs(candidate.puzzle_density - player.preferred_puzzle_density)
    puzzle_term = 1.1 - 0.55 * puzzle_gap

    if candidate.min_party <= player.party_size <= candidate.max_party:
        party_term = 1.25
    else:
        dist = min(
            abs(player.party_size - candidate.min_party),
            abs(player.party_size - candidate.max_party),
        )
        party_term = -0.9 * max(1, dist)

    theme_bonus = 0.8 if candidate.theme in player.preferred_themes else 0.0
    theme_mult = (theme_weights or {}).get(candidate.theme, 1.0)
    branch_bonus = 0.45 if player.preferred_branch and candidate.branch_id == player.preferred_branch else 0.0
    rating_term = (candidate.base_rating - 4.0) * 1.1

    raw_logit = (horror_term + puzzle_term + party_term + theme_bonus + branch_bonus + rating_term) * theme_mult
    breakdown = {
        "horror_term": horror_term,
        "puzzle_term": puzzle_term,
        "party_term": party_term,
        "theme_bonus": theme_bonus,
        "branch_bonus": branch_bonus,
        "rating_term": rating_term,
    }
    return raw_logit, breakdown


def score_and_calibrate_candidates(
    player: PlayerProfile,
    candidates: Sequence[EscapeRoomCandidate],
    temperature: float = 1.35,
    ood_distance_threshold: float = 3.4,
    ood_energy_threshold: float = -0.8,
    theme_weights: dict[str, float] | None = None,
) -> tuple[list[ThrillScoreResult], float, float]:
    """Score candidates, apply temperature scaling + stabilized softmax, and gate OOD rooms."""
    if not candidates:
        return [], 0.0, 0.0

    temp = max(float(temperature), 0.1)
    raw_logits: list[float] = []
    breakdowns: list[dict[str, float]] = []
    ood_dists: list[float] = []

    for cand in candidates:
        logit, bd = compute_room_match_logit(player, cand, theme_weights=theme_weights)
        raw_logits.append(logit)
        breakdowns.append(bd)
        ood_dists.append(compute_ood_distance(cand))

    # Free energy over 2-class active vs background logit pair [-|logit|, logit]
    energies = [
        -temp * log_sum_exp([logit / temp, 0.0]) if math.isfinite(logit) else 10.0
        for logit in raw_logits
    ]

    in_dist_indices = [
        idx
        for idx, (dist, energy, cand) in enumerate(zip(ood_dists, energies, candidates))
        if dist <= ood_distance_threshold
        and not (abs(raw_logits[idx]) > 25.0 and cand.raw_recall_logit is None)
        and (energy <= ood_energy_threshold or dist <= ood_distance_threshold * 0.85)
    ]

    softmax_weights = [0.0 for _ in candidates]
    if in_dist_indices:
        in_logits = [raw_logits[i] for i in in_dist_indices]
        in_probs = stabilized_softmax(in_logits, temperature=temp)
        for idx, w in zip(in_dist_indices, in_probs):
            softmax_weights[idx] = w

    raw_probs: list[float] = []
    cal_probs: list[float] = []
    labels = [1 if c.relevance_label > 0 else 0 for c in candidates]
    results: list[ThrillScoreResult] = []

    for idx, cand in enumerate(candidates):
        raw_logit = raw_logits[idx]
        dist = ood_dists[idx]
        energy = energies[idx]
        is_ood = idx not in in_dist_indices
        raw_p = stable_sigmoid(raw_logit)
        cal_p = 0.0 if is_ood else stable_sigmoid(raw_logit / temp)
        raw_probs.append(raw_p)
        cal_probs.append(cal_p)
        reason = ReasonCode.OOD_REJECTED.value if is_ood else ReasonCode.OK.value
        results.append(
            ThrillScoreResult(
                session_id=cand.session_id,
                raw_logit=raw_logit,
                calibrated_prob=cal_p,
                softmax_weight=softmax_weights[idx],
                ood_distance=dist,
                ood_energy=energy,
                is_ood=is_ood,
                reason_code=reason,
                feature_breakdown=breakdowns[idx],
            )
        )

    raw_ece = compute_ece(raw_probs, labels)
    cal_ece = compute_ece(cal_probs, labels)
    return results, raw_ece, cal_ece
