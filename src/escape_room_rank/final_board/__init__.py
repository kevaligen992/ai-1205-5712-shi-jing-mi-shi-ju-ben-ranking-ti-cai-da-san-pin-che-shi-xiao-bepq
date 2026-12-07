"""Weekend final-board (终榜) publishing with GM arrangements and replacement audit.

Public entry points::

    from escape_room_rank.final_board import FinalBoardService, run_final_board_scenario

The workflow covers urgent gap-one carpool arrangement before booking close,
minimal-move preservation of published boards, deterministic substitution
scope under GM conflicts, thread-safe cross-batch GM slot locking, withdrawal
tombstones with stale-roster rejection, quota-aware backup refill, and audit
recomputation of the theme-spreading gain on the post-refill final board.
"""

from .contracts import (
    AssignmentRecord,
    BatchPublishResult,
    BoardAssignmentRole,
    BoardBatch,
    BoardRowStatus,
    BoardSession,
    FinalBoardRow,
    FinalBoardResult,
    GmProfile,
    GmWithdrawalEvent,
    ReplacementScopeItem,
    RosterAssignment,
    RosterIngestResult,
    ScheduleRoster,
    ThemeSpreadAudit,
    UnresolvedFill,
    WithdrawalResult,
)
from .ledger import GmScheduleLedger, intervals_overlap
from .planner import choose_host, gm_eligible, is_gap_one_urgent, rank_substitutes
from .scenario import (
    build_final_board_service,
    parse_board_session,
    parse_branch_quotas,
    parse_gm_profile,
    parse_schedule_roster,
    publish_weekend_final_board,
    run_final_board_scenario,
    run_weekend_final_board,
)
from .service import FinalBoardService

# Descriptive alias for callers that prefer the business-level name.
WeekendFinalBoardService = FinalBoardService

__all__ = [
    "AssignmentRecord",
    "BatchPublishResult",
    "BoardAssignmentRole",
    "BoardBatch",
    "BoardRowStatus",
    "BoardSession",
    "FinalBoardRow",
    "FinalBoardResult",
    "FinalBoardService",
    "GmProfile",
    "GmScheduleLedger",
    "GmWithdrawalEvent",
    "ReplacementScopeItem",
    "RosterAssignment",
    "RosterIngestResult",
    "ScheduleRoster",
    "ThemeSpreadAudit",
    "UnresolvedFill",
    "WeekendFinalBoardService",
    "WithdrawalResult",
    "build_final_board_service",
    "choose_host",
    "gm_eligible",
    "intervals_overlap",
    "is_gap_one_urgent",
    "parse_board_session",
    "parse_branch_quotas",
    "parse_gm_profile",
    "parse_schedule_roster",
    "publish_weekend_final_board",
    "rank_substitutes",
    "run_final_board_scenario",
    "run_weekend_final_board",
]
