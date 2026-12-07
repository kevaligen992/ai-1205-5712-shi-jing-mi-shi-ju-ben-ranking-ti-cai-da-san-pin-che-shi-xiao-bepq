"""Public facade service for GM and branch slot allocation with policy-version cache."""

from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from escape_room_rank.core import canonical_hash

from .contracts import BranchDemand, GmSlotQuotaPlan, SessionQuotaCandidate
from .gm_allocator import admit_sessions_under_quota, allocate_hamilton_slots


class GmSlotQuotaService:
    """Allocates branch slots via Hamilton method and guards GM overlaps with version cache."""

    def __init__(
        self,
        edition_id: str = "default",
        config_hash: str = "0000000000000000",
        branch_budgets: dict[str, int] | None = None,
    ) -> None:
        self._edition_id = edition_id
        self._config_hash = config_hash
        self._branch_budgets = dict(branch_budgets or {})
        self._cache: dict[tuple[str, str, str], GmSlotQuotaPlan] = {}
        self.invalidation_count = 0

    @property
    def policy_stamp(self) -> tuple[str, str]:
        return (self._edition_id, self._config_hash)

    def sync_policy(
        self,
        edition_id: str,
        config_hash: str,
        branch_budgets: dict[str, int],
    ) -> bool:
        """Invalidate quota cache when policy edition_id or config_hash changes."""
        changed = (edition_id != self._edition_id) or (config_hash != self._config_hash)
        self._edition_id = edition_id
        self._config_hash = config_hash
        self._branch_budgets = dict(branch_budgets)
        if changed:
            self._cache.clear()
            self.invalidation_count += 1
        return changed

    def allocate_and_admit(
        self,
        demands: Sequence[BranchDemand],
        ordered_sessions: Sequence[SessionQuotaCandidate],
        total_slots: int,
    ) -> GmSlotQuotaPlan:
        sig = canonical_hash(
            {
                "total_slots": total_slots,
                "demands": [(d.branch_id, round(d.demand_weight, 6), d.max_capacity) for d in demands],
                "sessions": [(s.session_id, s.branch_id, s.gm_id, s.kickoff_ts) for s in ordered_sessions],
            }
        )
        key = (self._edition_id, self._config_hash, sig)
        cached = self._cache.get(key)
        if cached is not None:
            return replace(cached, cache_hit=True)

        bounded_demands = [
            BranchDemand(
                branch_id=d.branch_id,
                demand_weight=d.demand_weight,
                max_capacity=min(d.max_capacity, self._branch_budgets.get(d.branch_id, d.max_capacity)),
            )
            for d in demands
        ]
        allocations, sum_allocated = allocate_hamilton_slots(bounded_demands, total_slots=total_slots)
        expected_cap = min(total_slots, sum(max(0, d.max_capacity) for d in bounded_demands))
        conserved = sum_allocated == expected_cap
        admitted, deferred = admit_sessions_under_quota(ordered_sessions, allocations)
        plan = GmSlotQuotaPlan(
            edition_id=self._edition_id,
            config_hash=self._config_hash,
            total_slots_requested=total_slots,
            total_slots_allocated=sum_allocated,
            conserved=conserved,
            branch_allocations=tuple(allocations),
            admitted_session_ids=admitted,
            deferred_session_ids=deferred,
            cache_hit=False,
        )
        self._cache[key] = plan
        return plan

    def cache_size(self) -> int:
        return len(self._cache)
