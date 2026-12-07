"""GM and branch slot quota allocator subpackage."""

from .contracts import (
    BranchDemand,
    BranchSlotAllocation,
    GmSlotQuotaPlan,
    SessionQuotaCandidate,
)
from .service import GmSlotQuotaService

__all__ = [
    "BranchDemand",
    "BranchSlotAllocation",
    "GmSlotQuotaPlan",
    "GmSlotQuotaService",
    "SessionQuotaCandidate",
]
