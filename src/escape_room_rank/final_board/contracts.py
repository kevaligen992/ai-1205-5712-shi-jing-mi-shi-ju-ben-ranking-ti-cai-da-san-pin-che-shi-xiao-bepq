"""Public contracts for the weekend final-board (终榜) publishing workflow.

The final-board layer sits on top of the six-stage refined ranking engine and
adds the operational state machine required by the weekend opening rush:

* committed/published boards whose GM arrangements must be moved as little as
  possible;
* concurrent batch publishing with a single shared GM time-slot ledger;
* GM withdrawal (撤档) tombstones that reject late stale roster data;
* quota-aware substitute (候补主持) refill (补位/补齐);
* audit recomputation of the theme-spreading gain on the post-refill board.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class BoardAssignmentRole(str, Enum):
    """Why a GM is attached to a final-board row."""

    PUBLISHED_KEPT = "PUBLISHED_KEPT"
    BATCH_ASSIGNED = "BATCH_ASSIGNED"
    URGENT_ARRANGED = "URGENT_ARRANGED"
    CONFLICT_REASSIGNED = "CONFLICT_REASSIGNED"
    WITHDRAWAL_REFILL = "WITHDRAWAL_REFILL"


class BoardRowStatus(str, Enum):
    """Lifecycle status of a session on the authoritative final board."""

    ON_BOARD = "ON_BOARD"
    WITHDRAWN = "WITHDRAWN"
    DEFERRED = "DEFERRED"


class ReplacementTrigger(str, Enum):
    """System-decided reason for the substitution scope of one session."""

    GM_SLOT_CONFLICT = "GM_SLOT_CONFLICT"
    CROSS_BATCH_GM_CONFLICT = "CROSS_BATCH_GM_CONFLICT"
    GM_WITHDRAWAL_REFILL = "GM_WITHDRAWAL_REFILL"
    URGENT_ARRANGEMENT = "URGENT_ARRANGEMENT"


@dataclass(frozen=True)
class GmProfile:
    """A host (主持人) with home branch, qualified themes and suitability rating."""

    gm_id: str
    branch_id: str
    eligible_branches: tuple[str, ...] = field(default_factory=tuple)
    themes: tuple[str, ...] = field(default_factory=tuple)
    rating: float = 4.5
    active: bool = True
    note: str = ""

    def branches(self) -> tuple[str, ...]:
        return self.eligible_branches or (self.branch_id,)

    def to_dict(self) -> dict[str, Any]:
        return {
            "gm_id": self.gm_id,
            "branch_id": self.branch_id,
            "eligible_branches": list(self.branches()),
            "themes": list(self.themes),
            "rating": round(float(self.rating), 4),
            "active": self.active,
            "note": self.note,
        }


@dataclass(frozen=True)
class BoardSession:
    """One refined-ranking session entering the final-board arrangement stage."""

    session_id: str
    theme: str
    branch_id: str
    kickoff_ts: int
    duration_minutes: int = 90
    rank: int = 10**6
    utility_score: float = 0.0
    raw_score: float | None = None
    relevance_label: int = 1
    horror_level: float = 2.5
    title: str = ""
    room_id: str = ""
    # Roster-preferred host (the candidate's original gm_id). None => use gm_id.
    preferred_gm_id: str | None = None
    gm_id: str | None = None
    current_players: int = 0
    min_party: int = 0
    max_party: int = 6
    open_ts: int = 0
    query_ts: int | None = None
    party_size: int = 1
    urgent: bool | None = None
    batch_id: str = ""
    tags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def start_ts(self) -> int:
        return int(self.kickoff_ts)

    @property
    def end_ts(self) -> int:
        return int(self.kickoff_ts) + max(1, int(self.duration_minutes)) * 60

    def preferred_host(self) -> str | None:
        return self.preferred_gm_id or self.gm_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "room_id": self.room_id or self.session_id,
            "title": self.title,
            "theme": self.theme,
            "branch_id": self.branch_id,
            "kickoff_ts": self.kickoff_ts,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "duration_minutes": self.duration_minutes,
            "rank": self.rank,
            "utility_score": round(float(self.utility_score), 6),
            "raw_score": None if self.raw_score is None else round(float(self.raw_score), 6),
            "relevance_label": self.relevance_label,
            "horror_level": self.horror_level,
            "preferred_gm_id": self.preferred_host(),
            "current_players": self.current_players,
            "min_party": self.min_party,
            "max_party": self.max_party,
            "open_ts": self.open_ts,
            "party_size": self.party_size,
            "urgent": self.urgent,
            "batch_id": self.batch_id,
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class BoardBatch:
    """One concurrently-publishable batch of refined sessions."""

    batch_id: str
    sessions: tuple[BoardSession, ...]
    revision: int = 0
    published_at_ts: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "revision": self.revision,
            "published_at_ts": self.published_at_ts,
            "sessions": [s.to_dict() for s in self.sessions],
        }


@dataclass(frozen=True)
class GmWithdrawalEvent:
    """A host temporarily withdraws (主持临时撤档) at an ordered event revision."""

    gm_id: str
    event_ts: int
    revision: int = 0
    reason: str = "GM_TEMPORARY_WITHDRAWAL"


@dataclass(frozen=True)
class RosterAssignment:
    """One assignment line from an (possibly late-arriving) schedule roster."""

    session_id: str
    gm_id: str


@dataclass(frozen=True)
class ScheduleRoster:
    """A late-arriving old schedule snapshot with monotonic revision / as-of time."""

    roster_id: str
    assignments: tuple[RosterAssignment, ...]
    revision: int | None = None
    as_of_ts: int | None = None
    arrived_ts: int | None = None


@dataclass(frozen=True)
class ReplacementScopeItem:
    """The system-decided minimal substitution scope for one affected session."""

    session_id: str
    branch_id: str
    from_gm_id: str | None
    to_gm_id: str
    trigger: str
    reason: str
    fit_score: float = 0.0
    occupied_by_session_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "branch_id": self.branch_id,
            "from_gm_id": self.from_gm_id,
            "to_gm_id": self.to_gm_id,
            "trigger": self.trigger,
            "reason": self.reason,
            "fit_score": round(float(self.fit_score), 6),
            "occupied_by_session_id": self.occupied_by_session_id,
        }


@dataclass(frozen=True)
class AssignmentRecord:
    """Committed GM interval assignment for a board session."""

    session_id: str
    gm_id: str
    start_ts: int
    end_ts: int
    role: str
    reason_code: str
    moved: bool
    original_gm_id: str | None = None
    batch_id: str = ""
    revision: int = 0
    urgent: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "gm_id": self.gm_id,
            "start_ts": self.start_ts,
            "end_ts": self.end_ts,
            "role": self.role,
            "reason_code": self.reason_code,
            "moved": self.moved,
            "original_gm_id": self.original_gm_id,
            "batch_id": self.batch_id,
            "revision": self.revision,
            "urgent": self.urgent,
        }


@dataclass(frozen=True)
class BatchPublishResult:
    """Receipt for one batch publish, including conflict resolution scope."""

    batch_id: str
    revision: int
    accepted_session_ids: tuple[str, ...]
    deferred_session_ids: tuple[str, ...]
    duplicate_session_ids: tuple[str, ...]
    assignments: tuple[AssignmentRecord, ...]
    replacement_scope: tuple[ReplacementScopeItem, ...]
    conflicts: tuple[dict[str, Any], ...]
    cache_or_idempotent: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "revision": self.revision,
            "accepted_session_ids": list(self.accepted_session_ids),
            "deferred_session_ids": list(self.deferred_session_ids),
            "duplicate_session_ids": list(self.duplicate_session_ids),
            "assignments": [a.to_dict() for a in self.assignments],
            "replacement_scope": [s.to_dict() for s in self.replacement_scope],
            "conflicts": list(self.conflicts),
            "idempotent_replay": self.cache_or_idempotent,
        }


@dataclass(frozen=True)
class UnresolvedFill:
    """A withdrawn session that could not be refilled."""

    session_id: str
    gm_id: str
    reason_code: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "gm_id": self.gm_id,
            "reason_code": self.reason_code,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class WithdrawalResult:
    """Receipt for a GM withdrawal plus automatic quota-aware refill."""

    gm_id: str
    event_ts: int
    revision: int
    reason: str
    withdrawn_session_ids: tuple[str, ...]
    refilled: tuple[ReplacementScopeItem, ...]
    unresolved: tuple[UnresolvedFill, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gm_id": self.gm_id,
            "event_ts": self.event_ts,
            "revision": self.revision,
            "reason": self.reason,
            "withdrawn_session_ids": list(self.withdrawn_session_ids),
            "refilled": [r.to_dict() for r in self.refilled],
            "unresolved": [u.to_dict() for u in self.unresolved],
        }


@dataclass(frozen=True)
class RosterIngestResult:
    """Guard result for a late-arriving schedule roster."""

    roster_id: str
    stale: bool
    reason_code: str
    revision: int | None
    as_of_ts: int | None
    rejected_session_ids: tuple[str, ...]
    rejected_assignments: tuple[dict[str, str], ...]
    resurrected_session_ids: tuple[str, ...]
    observed_session_ids: tuple[str, ...]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "roster_id": self.roster_id,
            "stale": self.stale,
            "reason_code": self.reason_code,
            "revision": self.revision,
            "as_of_ts": self.as_of_ts,
            "rejected_session_ids": list(self.rejected_session_ids),
            "rejected_assignments": [dict(a) for a in self.rejected_assignments],
            "resurrected_session_ids": list(self.resurrected_session_ids),
            "observed_session_ids": list(self.observed_session_ids),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class FinalBoardRow:
    """One authoritative row of the issued final board with its host arrangement."""

    rank: int
    session_id: str
    room_id: str
    title: str
    theme: str
    branch_id: str
    gm_id: str
    original_gm_id: str | None
    assignment_role: str
    status: str
    reason_code: str
    moved: bool
    urgent: bool
    kickoff_ts: int
    end_ts: int
    duration_minutes: int
    utility_score: float
    raw_score: float | None
    relevance_label: int
    batch_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "session_id": self.session_id,
            "room_id": self.room_id,
            "title": self.title,
            "theme": self.theme,
            "branch_id": self.branch_id,
            "gm_id": self.gm_id,
            "original_gm_id": self.original_gm_id,
            "assignment_role": self.assignment_role,
            "status": self.status,
            "reason_code": self.reason_code,
            "moved": self.moved,
            "urgent": self.urgent,
            "kickoff_ts": self.kickoff_ts,
            "end_ts": self.end_ts,
            "duration_minutes": self.duration_minutes,
            "utility_score": round(self.utility_score, 6),
            "raw_score": None if self.raw_score is None else round(self.raw_score, 6),
            "relevance_label": self.relevance_label,
            "batch_id": self.batch_id,
        }


@dataclass(frozen=True)
class ThemeSpreadAudit:
    """Audit recomputation of theme-spreading gains on the post-refill final board."""

    recomputed_after_replacement: bool
    top_k: int
    spread_window: int
    audited_session_ids: tuple[str, ...]
    before_replacement: dict[str, Any]
    raw_baseline: dict[str, Any]
    final_board_order: dict[str, Any]
    mmr_recomputed: dict[str, Any]
    ild_gain: float
    ndcg_gain: float
    board_ild_gain: float
    board_ndcg_gain: float
    replacement_ild_delta: float
    replacement_ndcg_delta: float
    carpool_urgent_promoted: int
    trace_id: str
    edition_id: str
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "recomputed_after_replacement": self.recomputed_after_replacement,
            "top_k": self.top_k,
            "spread_window": self.spread_window,
            "audited_session_ids": list(self.audited_session_ids),
            "before_replacement": self.before_replacement,
            "raw_baseline": self.raw_baseline,
            "final_board_order": self.final_board_order,
            "mmr_recomputed": self.mmr_recomputed,
            "theme_spread_gain": {
                "ild_gain": round(self.ild_gain, 6),
                "ndcg_gain": round(self.ndcg_gain, 6),
            },
            "board_order_gain_vs_raw": {
                "ild_gain": round(self.board_ild_gain, 6),
                "ndcg_gain": round(self.board_ndcg_gain, 6),
            },
            "replacement_metric_delta": {
                "ild_delta": round(self.replacement_ild_delta, 6),
                "ndcg_delta": round(self.replacement_ndcg_delta, 6),
            },
            "carpool_urgent_promoted": self.carpool_urgent_promoted,
            "trace_id": self.trace_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class FinalBoardResult:
    """Complete outcome of one weekend final-board issuing run."""

    board_id: str
    request_id: str
    query_ts: int
    final_board: tuple[FinalBoardRow, ...]
    deferred_rows: tuple[FinalBoardRow, ...]  # DEFERRED or still-WITHDRAWN (unfilled) rows
    assignments: tuple[AssignmentRecord, ...]
    batch_results: tuple[BatchPublishResult, ...]
    withdrawal_results: tuple[WithdrawalResult, ...]
    roster_results: tuple[RosterIngestResult, ...]
    replacement_scope: tuple[ReplacementScopeItem, ...]
    published_board_ids: tuple[str, ...]
    displacement: dict[str, int]
    quota_snapshot: dict[str, dict[str, int]]
    invariants: dict[str, Any]
    audit: ThemeSpreadAudit | None
    events: tuple[dict[str, Any], ...]
    policy_stamp: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "board_id": self.board_id,
            "request_id": self.request_id,
            "query_ts": self.query_ts,
            "status": "OK" if self.invariants.get("ok", False) else "INVARIANT_VIOLATION",
            "final_board": [r.to_dict() for r in self.final_board],
            "deferred_sessions": [r.to_dict() for r in self.deferred_rows],
            "assignments": [a.to_dict() for a in self.assignments],
            "batch_results": [b.to_dict() for b in self.batch_results],
            "withdrawal_results": [w.to_dict() for w in self.withdrawal_results],
            "late_roster_results": [r.to_dict() for r in self.roster_results],
            "replacement_scope": [s.to_dict() for s in self.replacement_scope],
            "published_board_ids": list(self.published_board_ids),
            "displacement": dict(self.displacement),
            "quota_snapshot": self.quota_snapshot,
            "invariants": self.invariants,
            "theme_spread_audit": self.audit.to_dict() if self.audit else None,
            "event_log": list(self.events),
            "policy_stamp": dict(self.policy_stamp),
        }
