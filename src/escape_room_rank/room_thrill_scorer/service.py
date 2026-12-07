"""Public facade service for room thrill scoring, temperature scaling, and OOD filtering."""

from __future__ import annotations

from typing import Sequence

from .contracts import CalibrationReport, EscapeRoomCandidate, PlayerProfile, ThrillScoreResult
from .thrill_model import (
    compute_ece,
    fit_temperature,
    log_sum_exp,
    score_and_calibrate_candidates,
    stabilized_softmax,
)


class RoomThrillScorerService:
    """Scores candidate sessions with stabilized softmax, calibrated probabilities, and OOD gates."""

    def __init__(
        self,
        temperature: float = 1.35,
        ood_distance_threshold: float = 3.4,
        ood_energy_threshold: float = -0.8,
        theme_weights: dict[str, float] | None = None,
    ) -> None:
        self.temperature = temperature
        self.ood_distance_threshold = ood_distance_threshold
        self.ood_energy_threshold = ood_energy_threshold
        self.theme_weights = dict(theme_weights or {})

    def score_candidates(
        self,
        player: PlayerProfile,
        candidates: Sequence[EscapeRoomCandidate],
    ) -> CalibrationReport:
        results, raw_ece, cal_ece = score_and_calibrate_candidates(
            player=player,
            candidates=candidates,
            temperature=self.temperature,
            ood_distance_threshold=self.ood_distance_threshold,
            ood_energy_threshold=self.ood_energy_threshold,
            theme_weights=self.theme_weights,
        )
        ood_ids = tuple(r.session_id for r in results if r.is_ood)
        return CalibrationReport(
            temperature=self.temperature,
            raw_ece=raw_ece,
            calibrated_ece=cal_ece,
            ood_rejected_ids=ood_ids,
            results=tuple(results),
        )

    def calibrate_temperature(self, logits: Sequence[float], labels: Sequence[int]) -> float:
        fitted = fit_temperature(logits, labels)
        self.temperature = fitted
        return fitted

    def compute_softmax(self, logits: Sequence[float], temperature: float | None = None) -> list[float]:
        return stabilized_softmax(logits, temperature=temperature or self.temperature)

    def compute_log_sum_exp(self, logits: Sequence[float]) -> float:
        return log_sum_exp(logits)

    def evaluate_ece(self, probs: Sequence[float], labels: Sequence[int], num_bins: int = 5) -> float:
        return compute_ece(probs, labels, num_bins=num_bins)

    def by_session(self, report: CalibrationReport) -> dict[str, ThrillScoreResult]:
        return {item.session_id: item for item in report.results}
