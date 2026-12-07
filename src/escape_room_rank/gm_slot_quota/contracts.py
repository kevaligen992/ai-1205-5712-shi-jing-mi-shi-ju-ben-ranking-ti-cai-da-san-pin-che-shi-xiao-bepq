"""Public contracts for Hamilton GM/branch slot quota allocation and conservation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BranchDemand:
    """Weekend demand weight and physical room capacity for one branch."""

    branch_id: str
    demand_weight: float
    max_capacity: int = 999


@dataclass(frozen=True)
class BranchSlotAllocation:
    """Allocated slot count and exact largest-remainder trace for one branch."""

    branch_id: str
    demand_weight: float
    exact_quota: str
    base_slots: int
    remainder: str
    allocated_slots: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "demand_weight": round(self.demand_weight, 6),
            "exact_quota": self.exact_quota,
            "base_slots": self.base_slots,
            "remainder": self.remainder,
            "allocated_slots": self.allocated_slots,
        }


@dataclass(frozen=True)
class SessionQuotaCandidate:
    """Ranked session candidate checked against branch slot budget and GM concurrency."""

    session_id: str
    branch_id: str
    gm_id: str
    kickoff_ts: int
    duration_minutes: int


@dataclass(frozen=True)
class GmSlotQuotaPlan:
    """Conserved Hamilton branch slot allocation and session admission flags."""

    edition_id: str
    config_hash: str
    total_slots_requested: int
    total_slots_allocated: int
    conserved: bool
    branch_allocations: tuple[BranchSlotAllocation, ...]
    admitted_session_ids: tuple[str, ...]
    deferred_session_ids: tuple[str, ...]
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "total_slots_requested": self.total_slots_requested,
            "total_slots_allocated": self.total_slots_allocated,
            "conserved": self.conserved,
            "branch_allocations": [a.to_dict() for a in self.branch_allocations],
            "admitted_session_ids": list(self.admitted_session_ids),
            "deferred_session_ids": list(self.deferred_session_ids),
            "cache_hit": self.cache_hit,
        }
