"""Public contracts for escape room ranking policy editions and cache stamps."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PolicyEditionStamp:
    """Immutable cache-key version stamp propagated to downstream ranking modules."""

    edition_id: str
    config_hash: str
    version_seq: int

    def cache_key_prefix(self) -> tuple[str, str, int]:
        return (self.edition_id, self.config_hash, self.version_seq)

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "version_seq": self.version_seq,
        }


@dataclass(frozen=True)
class PolicyEdition:
    """Complete versioned ranking policy stored in SQLite WAL."""

    edition_id: str
    config_hash: str
    version_seq: int
    status: str
    theme_spread_window: int
    mmr_lambda: float
    carpool_needs_one_boost: float
    carpool_urgent_minutes: int
    thrill_temperature: float
    ood_distance_threshold: float
    ood_energy_threshold: float
    fatigue_half_life_hours: float
    ips_clip_min: float
    top_k: int
    theme_weights: dict[str, float] = field(default_factory=dict)
    branch_slot_budgets: dict[str, int] = field(default_factory=dict)
    created_at: int = 0

    def stamp(self) -> PolicyEditionStamp:
        return PolicyEditionStamp(
            edition_id=self.edition_id,
            config_hash=self.config_hash,
            version_seq=self.version_seq,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "version_seq": self.version_seq,
            "status": self.status,
            "theme_spread_window": self.theme_spread_window,
            "mmr_lambda": self.mmr_lambda,
            "carpool_needs_one_boost": self.carpool_needs_one_boost,
            "carpool_urgent_minutes": self.carpool_urgent_minutes,
            "thrill_temperature": self.thrill_temperature,
            "ood_distance_threshold": self.ood_distance_threshold,
            "ood_energy_threshold": self.ood_energy_threshold,
            "fatigue_half_life_hours": self.fatigue_half_life_hours,
            "ips_clip_min": self.ips_clip_min,
            "top_k": self.top_k,
            "theme_weights": dict(self.theme_weights),
            "branch_slot_budgets": dict(self.branch_slot_budgets),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class PolicyPatchRequest:
    """Validated mutation request for creating and activating a new policy edition."""

    edition_id: str
    expected_version_seq: int | None = None
    theme_spread_window: int | None = None
    mmr_lambda: float | None = None
    carpool_needs_one_boost: float | None = None
    carpool_urgent_minutes: int | None = None
    thrill_temperature: float | None = None
    ood_distance_threshold: float | None = None
    ood_energy_threshold: float | None = None
    fatigue_half_life_hours: float | None = None
    ips_clip_min: float | None = None
    top_k: int | None = None
    theme_weights: dict[str, float] | None = None
    branch_slot_budgets: dict[str, int] | None = None
    reason: str = "manual_policy_update"
    timestamp: int = 1733400000


@dataclass(frozen=True)
class PolicyActivationReceipt:
    """Receipt emitted after policy activation or rollback with downstream invalidation list."""

    event_id: str
    previous_edition_id: str
    previous_hash: str
    active_edition: PolicyEdition
    invalidated_modules: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "previous_edition_id": self.previous_edition_id,
            "previous_hash": self.previous_hash,
            "active_edition": self.active_edition.to_dict(),
            "invalidated_modules": list(self.invalidated_modules),
            "reason": self.reason,
        }
