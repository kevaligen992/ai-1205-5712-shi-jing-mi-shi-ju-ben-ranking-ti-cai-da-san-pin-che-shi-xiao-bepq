"""Hamilton largest-remainder branch slot allocator with Decimal precision and GM conflict guard."""

from __future__ import annotations

from decimal import Decimal, ROUND_FLOOR
from typing import Sequence

from escape_room_rank.core import ValidationError

from .contracts import BranchDemand, BranchSlotAllocation, SessionQuotaCandidate


def allocate_hamilton_slots(
    demands: Sequence[BranchDemand],
    total_slots: int,
) -> tuple[list[BranchSlotAllocation], int]:
    """Allocate integer branch slots via Hamilton largest-remainder conserving exact total."""
    if total_slots < 0:
        raise ValidationError("NEGATIVE_SLOTS", f"total_slots must be non-negative, got {total_slots}")
    if not demands or total_slots == 0:
        return [
            BranchSlotAllocation(
                branch_id=d.branch_id,
                demand_weight=float(d.demand_weight),
                exact_quota="0.000000",
                base_slots=0,
                remainder="0.000000",
                allocated_slots=0,
            )
            for d in demands
        ], 0

    clean_demands = sorted(demands, key=lambda d: d.branch_id)
    cap_total = sum(max(0, d.max_capacity) for d in clean_demands)
    target_total = min(int(total_slots), cap_total)

    weights = [Decimal(str(max(0.0, float(d.demand_weight)))) for d in clean_demands]
    weight_sum = sum(weights, Decimal("0"))
    if weight_sum <= Decimal("0"):
        weights = [Decimal("1") for _ in clean_demands]
        weight_sum = Decimal(len(clean_demands))

    target_dec = Decimal(target_total)
    floors: list[int] = []
    remainders: list[Decimal] = []
    exact_quotas: list[Decimal] = []

    for d, w in zip(clean_demands, weights):
        quota = (w / weight_sum) * target_dec
        cap = max(0, d.max_capacity)
        floor_val = min(cap, int(quota.to_integral_value(rounding=ROUND_FLOOR)))
        rem = quota - Decimal(floor_val) if floor_val < cap else Decimal("-1")
        exact_quotas.append(quota)
        floors.append(floor_val)
        remainders.append(rem)

    allocated = list(floors)
    deficit = target_total - sum(allocated)

    # Distribute remaining slots by largest remainder, breaking ties deterministically by branch_id
    while deficit > 0:
        candidates = [
            idx
            for idx, d in enumerate(clean_demands)
            if allocated[idx] < max(0, d.max_capacity)
        ]
        if not candidates:
            break
        candidates.sort(key=lambda idx: (-remainders[idx], clean_demands[idx].branch_id))
        winner = candidates[0]
        allocated[winner] += 1
        remainders[winner] = remainders[winner] - Decimal("1")
        deficit -= 1

    alloc_rows = [
        BranchSlotAllocation(
            branch_id=d.branch_id,
            demand_weight=float(d.demand_weight),
            exact_quota=f"{q:.6f}",
            base_slots=fl,
            remainder=f"{max(Decimal('0'), q - Decimal(fl)):.6f}",
            allocated_slots=alloc,
        )
        for d, q, fl, alloc in zip(clean_demands, exact_quotas, floors, allocated)
    ]
    return alloc_rows, sum(allocated)


def admit_sessions_under_quota(
    ordered_sessions: Sequence[SessionQuotaCandidate],
    branch_allocations: Sequence[BranchSlotAllocation],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Admit ordered sessions respecting branch slot budgets and GM non-overlapping schedules."""
    remaining_budget = {row.branch_id: row.allocated_slots for row in branch_allocations}
    gm_intervals: dict[str, list[tuple[int, int]]] = {}
    admitted: list[str] = []
    deferred: list[str] = []

    for sess in ordered_sessions:
        budget = remaining_budget.get(sess.branch_id, 0)
        if budget <= 0:
            deferred.append(sess.session_id)
            continue

        start = int(sess.kickoff_ts)
        end = start + max(1, int(sess.duration_minutes)) * 60
        busy = gm_intervals.setdefault(sess.gm_id, [])
        overlaps = any(not (end <= s or start >= e) for s, e in busy)
        if overlaps:
            deferred.append(sess.session_id)
            continue

        busy.append((start, end))
        remaining_budget[sess.branch_id] = budget - 1
        admitted.append(sess.session_id)

    return tuple(admitted), tuple(deferred)
