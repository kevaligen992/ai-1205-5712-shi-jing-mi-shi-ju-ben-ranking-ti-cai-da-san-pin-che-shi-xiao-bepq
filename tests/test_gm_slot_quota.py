"""Unit tests for gm_slot_quota (, , GM concurrency guard)."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

_SRC = str(Path(__file__).resolve().parents[1] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from escape_room_rank.core import ValidationError
from escape_room_rank.gm_slot_quota import (
    BranchDemand,
    GmSlotQuotaService,
    SessionQuotaCandidate,
)


class TestGmSlotQuota(unittest.TestCase):
    def test_hamilton_largest_remainder_conservation(self) -> None:
        """Branch slot quotas sum strictly to total_slots without rounding drift."""
        svc = GmSlotQuotaService(edition_id="e1", config_hash="h1")
        demands = [
            BranchDemand(branch_id="branch_jing_an", demand_weight=1.0, max_capacity=20),
            BranchDemand(branch_id="branch_xuhui", demand_weight=1.0, max_capacity=20),
            BranchDemand(branch_id="branch_huangpu", demand_weight=1.0, max_capacity=20),
        ]
        plan = svc.allocate_and_admit(demands, ordered_sessions=[], total_slots=10)
        self.assertTrue(plan.conserved)
        self.assertEqual(plan.total_slots_allocated, 10)
        counts = sorted(a.allocated_slots for a in plan.branch_allocations)
        self.assertEqual(counts, [3, 3, 4])

    def test_naive_rounding_counterexample_vs_hamilton(self) -> None:
        """ anti-naive check: 3 equal shares of 10 naive-rounded give 9, Hamilton gives 10."""
        naive_sum = sum(round(10 / 3) for _ in range(3))
        self.assertNotEqual(naive_sum, 10)

        svc = GmSlotQuotaService(edition_id="e1", config_hash="h1")
        demands = [
            BranchDemand("b1", 3.33, 10),
            BranchDemand("b2", 3.33, 10),
            BranchDemand("b3", 3.34, 10),
        ]
        plan = svc.allocate_and_admit(demands, [], total_slots=10)
        self.assertEqual(plan.total_slots_allocated, 10)
        self.assertTrue(plan.conserved)

    def test_gm_overlapping_kickoff_exclusion(self) -> None:
        """A single GM cannot host two overlapping sessions simultaneously."""
        svc = GmSlotQuotaService(edition_id="e1", config_hash="h1")
        demands = [BranchDemand("branch_jing_an", 1.0, 10)]
        sessions = [
            SessionQuotaCandidate("s1", "branch_jing_an", "gm-lin", kickoff_ts=10000, duration_minutes=90),
            SessionQuotaCandidate("s2", "branch_jing_an", "gm-lin", kickoff_ts=12000, duration_minutes=90),
            SessionQuotaCandidate("s3", "branch_jing_an", "gm-chen", kickoff_ts=12000, duration_minutes=90),
        ]
        plan = svc.allocate_and_admit(demands, sessions, total_slots=5)
        self.assertEqual(plan.admitted_session_ids, ("s1", "s3"))
        self.assertEqual(plan.deferred_session_ids, ("s2",))

    def test_branch_capacity_cap_respected(self) -> None:
        """When total_slots exceeds sum of branch capacities, allocation saturates cleanly."""
        svc = GmSlotQuotaService(edition_id="e1", config_hash="h1", branch_budgets={"b1": 2, "b2": 3})
        demands = [BranchDemand("b1", 10.0, 10), BranchDemand("b2", 1.0, 10)]
        plan = svc.allocate_and_admit(demands, [], total_slots=8)
        self.assertTrue(plan.conserved)
        self.assertEqual(plan.total_slots_allocated, 5)
        alloc_map = {a.branch_id: a.allocated_slots for a in plan.branch_allocations}
        self.assertEqual(alloc_map, {"b1": 2, "b2": 3})

    def test_negative_slots_raises_validation_error(self) -> None:
        """Negative slot request raises explicit ValidationError."""
        svc = GmSlotQuotaService(edition_id="e1", config_hash="h1")
        with self.assertRaises(ValidationError):
            svc.allocate_and_admit([BranchDemand("b1", 1.0, 5)], [], total_slots=-2)

    def test_policy_sync_clears_quota_cache(self) -> None:
        """Changing policy edition/hash invalidates GmSlotQuotaService cache."""
        svc = GmSlotQuotaService(edition_id="v1", config_hash="h1", branch_budgets={"b1": 2})
        demands = [BranchDemand("b1", 1.0, 5)]
        p1 = svc.allocate_and_admit(demands, [], total_slots=3)
        p2 = svc.allocate_and_admit(demands, [], total_slots=3)
        self.assertFalse(p1.cache_hit)
        self.assertTrue(p2.cache_hit)
        self.assertTrue(svc.sync_policy("v2", "h2", {"b1": 3}))
        self.assertEqual(svc.cache_size(), 0)
        p3 = svc.allocate_and_admit(demands, [], total_slots=3)
        self.assertEqual(p3.total_slots_allocated, 3)


if __name__ == "__main__":
    unittest.main()
