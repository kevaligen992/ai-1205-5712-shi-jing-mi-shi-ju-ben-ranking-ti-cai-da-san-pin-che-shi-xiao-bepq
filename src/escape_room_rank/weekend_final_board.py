"""Top-level entry module for the weekend final-board (周末终榜) workflow.

The canonical implementation lives in :mod:`escape_room_rank.final_board`;
this module is a stable, business-named facade re-exporting the public API so
callers can use either::

    from escape_room_rank.final_board import FinalBoardService
    from escape_room_rank.weekend_final_board import WeekendFinalBoardPublisher, run_weekend_final_board

and the Chinese-task phrasing "从周末密室精排入口出具带主持安排的终榜" maps to
:func:`publish_weekend_final_board` / :func:`issue_weekend_final_board`.
"""

from __future__ import annotations

from typing import Any

from .final_board import (
    AssignmentRecord,
    BatchPublishResult,
    BoardAssignmentRole,
    BoardBatch,
    BoardRowStatus,
    BoardSession,
    FinalBoardRow,
    FinalBoardResult,
    FinalBoardService,
    GmProfile,
    GmScheduleLedger,
    GmWithdrawalEvent,
    ReplacementScopeItem,
    RosterAssignment,
    RosterIngestResult,
    ScheduleRoster,
    ThemeSpreadAudit,
    UnresolvedFill,
    WeekendFinalBoardService,
    WithdrawalResult,
    build_final_board_service,
    parse_board_session,
    parse_branch_quotas,
    parse_gm_profile,
    parse_schedule_roster,
    publish_weekend_final_board,
    run_final_board_scenario,
    run_weekend_final_board,
)

# Business-name aliases for the orchestrator class and one-shot entry.
WeekendFinalBoardPublisher = FinalBoardService
FinalBoardPublisher = FinalBoardService
run_final_board = run_final_board_scenario
issue_weekend_final_board = publish_weekend_final_board
build_final_board = run_final_board_scenario


def publish_final_board(scenario: dict[str, Any] | str, **kwargs: Any) -> dict[str, Any]:
    """Publish a final-board scenario (dict or JSON path) and return the result dict."""
    return run_final_board_scenario(scenario, **kwargs)


__all__ = [
    "AssignmentRecord",
    "BatchPublishResult",
    "BoardAssignmentRole",
    "BoardBatch",
    "BoardRowStatus",
    "BoardSession",
    "FinalBoardPublisher",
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
    "WeekendFinalBoardPublisher",
    "WeekendFinalBoardService",
    "WithdrawalResult",
    "build_final_board",
    "build_final_board_service",
    "issue_weekend_final_board",
    "parse_board_session",
    "parse_branch_quotas",
    "parse_gm_profile",
    "parse_schedule_roster",
    "publish_final_board",
    "publish_weekend_final_board",
    "run_final_board",
    "run_final_board_scenario",
    "run_weekend_final_board",
]
