"""Stateful coordinator for weekend final-board issuing.

``FinalBoardService`` owns the authoritative board state across the whole
opening rush:

1. seed the already-published board (committed GM arrangements, preserve them);
2. publish one or more batches (possibly concurrently) under a single lock and
   shared :class:`GmScheduleLedger`;
3. process GM withdrawals with monotonic revisions, tombstone the affected
   sessions and automatically refill them when branch quota and a suitable
   backup exist;
4. guard late-arriving stale roster data so withdrawn sessions can never be
   resurrected by old schedule snapshots;
5. recompute the theme-spreading gain audit from the post-refill final board
   and persist it through the rerank trace vault.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from typing import Any, Sequence

from escape_room_rank.core import ReasonCode
from escape_room_rank.escape_rerank_trace import AblationDelta, EscapeRerankTraceService
from escape_room_rank.theme_sliding_spread import ThemeCandidate, ThemeSlidingSpreadService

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
    RosterIngestResult,
    ScheduleRoster,
    ThemeSpreadAudit,
    UnresolvedFill,
    WithdrawalResult,
)
from .ledger import GmScheduleLedger
from .planner import (
    DEFAULT_URGENT_MINUTES,
    choose_host,
    is_gap_one_urgent,
    rank_substitutes,
)


@dataclass
class _RowState:
    """Mutable authoritative state for one board session."""

    session: BoardSession
    gm_id: str
    role: str
    status: str = BoardRowStatus.ON_BOARD.value
    reason_code: str = ReasonCode.OK.value
    original_gm_id: str | None = None
    moved: bool = False
    urgent: bool = False
    published: bool = False
    batch_id: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class _Tombstone:
    session_id: str
    gm_id: str
    withdrawal_revision: int
    event_ts: int
    withdrawal_gm_id: str
    refilled: bool = False
    fill_gm_id: str | None = None


class FinalBoardService:
    """Thread-safe final-board coordinator with revision-guarded state."""

    def __init__(
        self,
        *,
        gms: Sequence[GmProfile] = (),
        branch_quotas: dict[str, int] | None = None,
        query_ts: int = 0,
        urgent_minutes: int = DEFAULT_URGENT_MINUTES,
        top_k: int = 10,
        spread_window: int = 3,
        mmr_lambda: float = 0.68,
        theme_service: ThemeSlidingSpreadService | None = None,
        trace_service: EscapeRerankTraceService | None = None,
        db_path: str | None = None,
        edition_id: str = "final-board",
        config_hash: str = "0000000000000000",
        player_id: str = "weekend-board-player",
        board_id: str = "weekend-final-board",
        request_id: str = "weekend-final-board",
    ) -> None:
        self._lock = threading.RLock()
        self._ledger = GmScheduleLedger()
        self._gms: dict[str, GmProfile] = {gm.gm_id: replace(gm) for gm in gms}
        self._quotas: dict[str, int] = {str(k): int(v) for k, v in (branch_quotas or {}).items()}
        self._query_ts = int(query_ts)
        self._urgent_minutes = int(urgent_minutes)
        self._top_k = int(top_k)
        self._spread_window = int(spread_window)
        self._mmr_lambda = float(mmr_lambda)
        self._theme = theme_service or ThemeSlidingSpreadService(
            edition_id=edition_id,
            config_hash=config_hash,
            spread_window=self._spread_window,
            mmr_lambda=self._mmr_lambda,
            top_k=self._top_k,
        )
        self._trace = trace_service or EscapeRerankTraceService(db_path=db_path)
        self._edition_id = edition_id
        self._config_hash = config_hash
        self._player_id = player_id
        self.board_id = board_id
        self.request_id = request_id

        self._sessions: dict[str, BoardSession] = {}
        self._rows: dict[str, _RowState] = {}
        self._tombstones: dict[str, _Tombstone] = {}
        self._batch_results: dict[str, BatchPublishResult] = {}
        self._withdrawal_results: list[WithdrawalResult] = []
        self._roster_results: list[RosterIngestResult] = []
        self._scope: list[ReplacementScopeItem] = []
        self._events: list[dict[str, Any]] = []
        self._state_revision = 0
        self._last_state_ts = 0
        self._published_ids: set[str] = set()
        self._metric_snapshots: dict[str, dict[str, Any]] = {}
        self._audit: ThemeSpreadAudit | None = None

    # ------------------------------------------------------------------ setup

    def add_gm(self, gm: GmProfile) -> None:
        with self._lock:
            self._gms[gm.gm_id] = replace(gm)

    def set_branch_quota(self, branch_id: str, quota: int) -> None:
        with self._lock:
            self._quotas[str(branch_id)] = int(quota)

    def set_clock(self, query_ts: int) -> None:
        with self._lock:
            self._query_ts = int(query_ts)

    def _event(self, kind: str, **payload: Any) -> None:
        self._events.append({"seq": len(self._events) + 1, "kind": kind, **payload})

    def _ensure_gm(self, gm_id: str | None, session: BoardSession) -> str | None:
        """Auto-register a roster host so minimal inputs still arrange correctly."""
        if not gm_id:
            return None
        if gm_id not in self._gms:
            self._gms[gm_id] = GmProfile(
                gm_id=gm_id,
                branch_id=session.branch_id,
                eligible_branches=(session.branch_id,),
                themes=(session.theme,),
                rating=4.5,
                note="auto-registered from roster",
            )
        return gm_id

    def _is_urgent(self, session: BoardSession) -> bool:
        return is_gap_one_urgent(
            session, query_ts=self._query_ts or None, urgent_minutes=self._urgent_minutes
        )

    def _branch_active_count(self, branch_id: str) -> int:
        return sum(
            1
            for row in self._rows.values()
            if row.status == BoardRowStatus.ON_BOARD.value
            and row.session.branch_id == branch_id
        )

    # ------------------------------------------------------- published baseline

    def seed_published_board(
        self,
        sessions: Sequence[BoardSession],
        *,
        revision: int = 1,
        published_at_ts: int = 0,
    ) -> tuple[AssignmentRecord, ...]:
        """Commit an already-issued board. Its GM arrangements are preserved."""
        with self._lock:
            records: list[AssignmentRecord] = []
            for session in sessions:
                self._sessions[session.session_id] = session
                gm_id = self._ensure_gm(session.preferred_host(), session)
                if gm_id is None:
                    raise ValueError(f"published session {session.session_id} has no gm_id")
                self._ledger.commit(session.session_id, gm_id, session.start_ts, session.end_ts)
                urgent = self._is_urgent(session)
                row = _RowState(
                    session=session,
                    gm_id=gm_id,
                    role=BoardAssignmentRole.PUBLISHED_KEPT.value,
                    reason_code=ReasonCode.FINAL_BOARD_PUBLISHED.value,
                    original_gm_id=session.preferred_host(),
                    moved=False,
                    urgent=urgent,
                    published=True,
                    batch_id="published",
                )
                self._rows[session.session_id] = row
                self._published_ids.add(session.session_id)
                records.append(
                    AssignmentRecord(
                        session_id=session.session_id,
                        gm_id=gm_id,
                        start_ts=session.start_ts,
                        end_ts=session.end_ts,
                        role=row.role,
                        reason_code=row.reason_code,
                        moved=False,
                        original_gm_id=row.original_gm_id,
                        batch_id="published",
                        revision=revision,
                        urgent=urgent,
                    )
                )
            self._state_revision = max(self._state_revision, int(revision))
            self._last_state_ts = max(self._last_state_ts, int(published_at_ts))
            self._event(
                "published_board_seeded",
                revision=revision,
                published_at_ts=published_at_ts,
                session_ids=[s.session_id for s in sessions],
            )
            return tuple(records)

    # ------------------------------------------------------------- batch publish

    def publish_batch(self, batch: BoardBatch) -> BatchPublishResult:
        """Publish one batch atomically against the shared GM ledger."""
        with self._lock:
            if batch.batch_id in self._batch_results:
                return replace_result_idempotent(self._batch_results[batch.batch_id])

            self._state_revision = max(self._state_revision, int(batch.revision))
            self._last_state_ts = max(self._last_state_ts, int(batch.published_at_ts))

            ordered = sorted(
                batch.sessions,
                key=lambda s: (0 if self._is_urgent(s) else 1, int(s.rank), s.session_id),
            )

            accepted: list[str] = []
            deferred: list[str] = []
            duplicates: list[str] = []
            assignments: list[AssignmentRecord] = []
            scope_items: list[ReplacementScopeItem] = []
            conflicts: list[dict[str, Any]] = []

            for session in ordered:
                self._sessions[session.session_id] = session

                existing = self._rows.get(session.session_id)
                if existing is not None and existing.status == BoardRowStatus.ON_BOARD.value:
                    duplicates.append(session.session_id)
                    conflicts.append(
                        {
                            "session_id": session.session_id,
                            "reason_code": ReasonCode.BATCH_DUPLICATE_SKIPPED.value,
                            "detail": "session already on board; committed arrangement kept",
                        }
                    )
                    continue

                quota = self._quotas.get(session.branch_id)
                if quota is not None and self._branch_active_count(session.branch_id) >= quota:
                    self._rows[session.session_id] = _RowState(
                        session=session,
                        gm_id=session.preferred_host() or "",
                        role=BoardAssignmentRole.BATCH_ASSIGNED.value,
                        status=BoardRowStatus.DEFERRED.value,
                        reason_code=ReasonCode.BRANCH_QUOTA_EXHAUSTED.value,
                        original_gm_id=session.preferred_host(),
                        urgent=self._is_urgent(session),
                        batch_id=batch.batch_id,
                    )
                    deferred.append(session.session_id)
                    conflicts.append(
                        {
                            "session_id": session.session_id,
                            "branch_id": session.branch_id,
                            "reason_code": ReasonCode.BRANCH_QUOTA_EXHAUSTED.value,
                            "quota": quota,
                        }
                    )
                    self._event("session_deferred_quota", session_id=session.session_id,
                                branch_id=session.branch_id, quota=quota)
                    continue

                self._ensure_gm(session.preferred_host(), session)
                urgent = self._is_urgent(session)
                gm_id, fit, scope, detail = choose_host(
                    session,
                    self._gms,
                    self._ledger,
                    trigger="GM_SLOT_CONFLICT",
                    reason_prefix=f"batch {batch.batch_id}",
                )
                if detail is not None:
                    conflicts.append(detail)

                # Upgrade the scope trigger when the contested booking was committed
                # by a different batch (the two-batch concurrent publishing rule).
                if scope is not None and detail and detail.get("overlaps_with_session_id"):
                    occupant = self._rows.get(str(detail["overlaps_with_session_id"]))
                    occupant_batch = occupant.batch_id if occupant is not None else ""
                    if occupant_batch and occupant_batch != batch.batch_id:
                        scope = replace(
                            scope,
                            trigger="CROSS_BATCH_GM_CONFLICT",
                            reason=scope.reason.replace(
                                "preferred host",
                                f"cross-batch conflict with {occupant_batch}; preferred host",
                            ),
                        )

                if gm_id is None:
                    reason = (detail or {}).get("reason_code", ReasonCode.NO_SUITABLE_SUBSTITUTE.value)
                    self._rows[session.session_id] = _RowState(
                        session=session,
                        gm_id="",
                        role=BoardAssignmentRole.BATCH_ASSIGNED.value,
                        status=BoardRowStatus.DEFERRED.value,
                        reason_code=str(reason),
                        original_gm_id=session.preferred_host(),
                        urgent=urgent,
                        batch_id=batch.batch_id,
                    )
                    deferred.append(session.session_id)
                    self._event("session_deferred_no_gm", session_id=session.session_id,
                                reason_code=reason)
                    continue

                self._ledger.commit(session.session_id, gm_id, session.start_ts, session.end_ts)
                moved = scope is not None
                if scope is not None:
                    scope_items.append(scope)
                    self._scope.append(scope)
                    role = BoardAssignmentRole.CONFLICT_REASSIGNED.value
                    reason_code = ReasonCode.GM_SLOT_CONFLICT.value
                elif urgent:
                    role = BoardAssignmentRole.URGENT_ARRANGED.value
                    reason_code = ReasonCode.URGENT_ARRANGED.value
                else:
                    role = BoardAssignmentRole.BATCH_ASSIGNED.value
                    reason_code = ReasonCode.OK.value

                row = _RowState(
                    session=session,
                    gm_id=gm_id,
                    role=role,
                    reason_code=reason_code,
                    original_gm_id=session.preferred_host(),
                    moved=moved,
                    urgent=urgent,
                    batch_id=batch.batch_id,
                )
                self._rows[session.session_id] = row
                # A newer authoritative batch may re-admit a previously withdrawn
                # session; reconcile its tombstone so the stale-guard invariant
                # only flags resurrections caused by old roster data.
                tomb = self._tombstones.get(session.session_id)
                if tomb is not None and not tomb.refilled:
                    self._tombstones[session.session_id] = _Tombstone(
                        session_id=tomb.session_id,
                        gm_id=tomb.gm_id,
                        withdrawal_revision=tomb.withdrawal_revision,
                        event_ts=tomb.event_ts,
                        withdrawal_gm_id=tomb.withdrawal_gm_id,
                        refilled=True,
                        fill_gm_id=gm_id,
                    )
                accepted.append(session.session_id)
                assignments.append(
                    AssignmentRecord(
                        session_id=session.session_id,
                        gm_id=gm_id,
                        start_ts=session.start_ts,
                        end_ts=session.end_ts,
                        role=role,
                        reason_code=reason_code,
                        moved=moved,
                        original_gm_id=session.preferred_host(),
                        batch_id=batch.batch_id,
                        revision=batch.revision,
                        urgent=urgent,
                    )
                )
                if moved:
                    self._event(
                        "conflict_substitution",
                        batch_id=batch.batch_id,
                        **scope.to_dict(),
                    )
                else:
                    self._event(
                        "batch_assignment_committed",
                        batch_id=batch.batch_id,
                        session_id=session.session_id,
                        gm_id=gm_id,
                        urgent=urgent,
                    )

            result = BatchPublishResult(
                batch_id=batch.batch_id,
                revision=batch.revision,
                accepted_session_ids=tuple(accepted),
                deferred_session_ids=tuple(deferred),
                duplicate_session_ids=tuple(duplicates),
                assignments=tuple(assignments),
                replacement_scope=tuple(scope_items),
                conflicts=tuple(conflicts),
            )
            self._batch_results[batch.batch_id] = result
            self._event(
                "batch_published",
                batch_id=batch.batch_id,
                revision=batch.revision,
                accepted=accepted,
                deferred=deferred,
                scope=[s.to_dict() for s in scope_items],
            )
            return result

    # ------------------------------------------------------------- withdrawal

    def withdraw_gm(self, event: GmWithdrawalEvent) -> WithdrawalResult:
        """Withdraw a host, tombstone affected sessions, and auto-refill them."""
        with self._lock:
            gm = self._gms.get(event.gm_id)
            if gm is not None:
                self._gms[event.gm_id] = replace(gm, active=False, note=gm.note or event.reason)
            self._state_revision = max(self._state_revision, int(event.revision))
            self._last_state_ts = max(self._last_state_ts, int(event.event_ts))
            self._event(
                "gm_withdrawal_received",
                gm_id=event.gm_id,
                event_ts=event.event_ts,
                revision=event.revision,
                reason=event.reason,
            )

            affected = [
                row.session.session_id
                for row in self._rows.values()
                if row.status == BoardRowStatus.ON_BOARD.value and row.gm_id == event.gm_id
            ]
            affected.sort(key=lambda sid: (int(self._rows[sid].session.rank), sid))

            withdrawn_ids: list[str] = []
            refilled: list[ReplacementScopeItem] = []
            unresolved: list[UnresolvedFill] = []

            for sid in affected:
                row = self._rows[sid]
                session = row.session
                self._ledger.release_session(sid)
                row.status = BoardRowStatus.WITHDRAWN.value
                row.reason_code = ReasonCode.GM_WITHDRAWN.value
                row.history.append(
                    {"at": event.event_ts, "revision": event.revision, "action": "withdraw",
                     "gm_id": event.gm_id}
                )
                self._tombstones[sid] = _Tombstone(
                    session_id=sid,
                    gm_id=row.gm_id,
                    withdrawal_revision=int(event.revision),
                    event_ts=int(event.event_ts),
                    withdrawal_gm_id=event.gm_id,
                )
                withdrawn_ids.append(sid)
                self._event("session_withdrawn", session_id=sid, gm_id=event.gm_id,
                            revision=event.revision)

                fill = self._refill_one(session, event)
                if isinstance(fill, ReplacementScopeItem):
                    refilled.append(fill)
                else:
                    unresolved.append(fill)

            result = WithdrawalResult(
                gm_id=event.gm_id,
                event_ts=event.event_ts,
                revision=event.revision,
                reason=event.reason,
                withdrawn_session_ids=tuple(withdrawn_ids),
                refilled=tuple(refilled),
                unresolved=tuple(unresolved),
            )
            self._withdrawal_results.append(result)
            self._event(
                "withdrawal_settled",
                gm_id=event.gm_id,
                withdrawn=withdrawn_ids,
                refilled=[r.to_dict() for r in refilled],
                unresolved=[u.to_dict() for u in unresolved],
            )
            return result

    def _refill_one(
        self, session: BoardSession, event: GmWithdrawalEvent
    ) -> ReplacementScopeItem | UnresolvedFill:
        """Attempt quota + suitable-backup refill for one withdrawn session."""
        sid = session.session_id
        quota = self._quotas.get(session.branch_id)
        if quota is not None and self._branch_active_count(session.branch_id) >= quota:
            reason = ReasonCode.BRANCH_QUOTA_EXHAUSTED.value
            detail = f"branch {session.branch_id} quota {quota} already occupied"
            self._mark_unresolved(sid, event.gm_id, reason, detail, event)
            return UnresolvedFill(sid, event.gm_id, reason, detail)

        backups = rank_substitutes(
            self._gms.values(),
            session,
            self._ledger,
            exclude_gm_ids=(event.gm_id,),
        )
        if not backups:
            reason = ReasonCode.NO_SUITABLE_SUBSTITUTE.value
            detail = (
                f"no active eligible backup for theme={session.theme} "
                f"branch={session.branch_id} at [{session.start_ts},{session.end_ts})"
            )
            self._mark_unresolved(sid, event.gm_id, reason, detail, event)
            return UnresolvedFill(sid, event.gm_id, reason, detail)

        chosen, fit = backups[0]
        self._ledger.commit(sid, chosen.gm_id, session.start_ts, session.end_ts)
        row = self._rows[sid]
        previous_gm = row.gm_id
        row.gm_id = chosen.gm_id
        row.status = BoardRowStatus.ON_BOARD.value
        row.role = BoardAssignmentRole.WITHDRAWAL_REFILL.value
        row.reason_code = ReasonCode.SUBSTITUTE_FILL.value
        row.moved = True
        if not row.original_gm_id:
            row.original_gm_id = previous_gm
        row.history.append(
            {"at": event.event_ts, "revision": event.revision, "action": "refill",
             "from_gm_id": event.gm_id, "to_gm_id": chosen.gm_id, "fit": round(fit, 4)}
        )
        tomb = self._tombstones[sid]
        self._tombstones[sid] = _Tombstone(
            session_id=tomb.session_id,
            gm_id=tomb.gm_id,
            withdrawal_revision=tomb.withdrawal_revision,
            event_ts=tomb.event_ts,
            withdrawal_gm_id=tomb.withdrawal_gm_id,
            refilled=True,
            fill_gm_id=chosen.gm_id,
        )
        scope = ReplacementScopeItem(
            session_id=sid,
            branch_id=session.branch_id,
            from_gm_id=event.gm_id,
            to_gm_id=chosen.gm_id,
            trigger="GM_WITHDRAWAL_REFILL",
            reason=(
                f"GM {event.gm_id} withdrew; branch quota available and backup "
                f"{chosen.gm_id} eligible/free (fit={fit:.3f}); board gap filled"
            ),
            fit_score=fit,
        )
        self._scope.append(scope)
        self._event("session_refilled", **scope.to_dict())
        return scope

    def _mark_unresolved(
        self,
        sid: str,
        gm_id: str,
        reason: str,
        detail: str,
        event: GmWithdrawalEvent,
    ) -> None:
        row = self._rows[sid]
        row.status = BoardRowStatus.WITHDRAWN.value
        row.reason_code = reason
        row.history.append(
            {"at": event.event_ts, "revision": event.revision, "action": "unresolved",
             "reason_code": reason, "detail": detail}
        )
        self._event("withdrawal_unresolved", session_id=sid, gm_id=gm_id,
                    reason_code=reason, detail=detail)

    # ------------------------------------------------------------- stale roster

    def ingest_roster(self, roster: ScheduleRoster) -> RosterIngestResult:
        """Validate a late-arriving roster against revision/tombstone guards.

        The authoritative board is never mutated by roster ingestion: old
        schedule snapshots are rejected when stale, and every assignment is
        additionally checked against withdrawal tombstones and inactive hosts.
        This guarantees late old data cannot resurrect a withdrawn session.
        """
        with self._lock:
            assignments = tuple(roster.assignments)
            payload_ids = tuple(a.session_id for a in assignments)

            stale_by_rev = (
                roster.revision is not None
                and self._state_revision > 0
                and int(roster.revision) < self._state_revision
            )
            stale_by_ts = (
                roster.as_of_ts is not None
                and self._last_state_ts > 0
                and int(roster.as_of_ts) < self._last_state_ts
            )
            stale = stale_by_rev or stale_by_ts

            rejected: list[dict[str, str]] = []
            rejected_ids: list[str] = []
            resurrected: list[str] = []
            observed: list[str] = []

            if stale:
                for a in assignments:
                    rejected.append({"session_id": a.session_id, "gm_id": a.gm_id})
                    rejected_ids.append(a.session_id)
                    tomb = self._tombstones.get(a.session_id)
                    if tomb is not None and not tomb.refilled:
                        resurrected.append(a.session_id)
                reason = ReasonCode.STALE_SCHEDULE_REJECTED.value
                detail = (
                    f"roster revision={roster.revision} as_of_ts={roster.as_of_ts} is older "
                    f"than board state revision={self._state_revision} ts={self._last_state_ts}; "
                    "late schedule data ignored"
                )
                result = RosterIngestResult(
                    roster_id=roster.roster_id,
                    stale=True,
                    reason_code=reason,
                    revision=roster.revision,
                    as_of_ts=roster.as_of_ts,
                    rejected_session_ids=tuple(rejected_ids),
                    rejected_assignments=tuple(rejected),
                    resurrected_session_ids=(),  # guard prevented any resurrection
                    observed_session_ids=(),
                    detail=detail + f"; would-have-tombstoned sessions={resurrected}",
                )
                self._roster_results.append(result)
                self._event("stale_roster_rejected", **result.to_dict())
                return result

            # Fresh payload: apply defensive per-assignment guards only.
            for a in assignments:
                observed.append(a.session_id)
                gm = self._gms.get(a.gm_id)
                tomb = self._tombstones.get(a.session_id)
                row = self._rows.get(a.session_id)
                if gm is not None and not gm.active:
                    rejected.append({"session_id": a.session_id, "gm_id": a.gm_id})
                    rejected_ids.append(a.session_id)
                    continue
                if tomb is not None and not tomb.refilled and (
                    roster.revision is None
                    or int(roster.revision) <= tomb.withdrawal_revision
                ):
                    # A roster at/before the withdrawal revision cannot revive it.
                    rejected.append({"session_id": a.session_id, "gm_id": a.gm_id})
                    rejected_ids.append(a.session_id)
                    if row is not None and row.status == BoardRowStatus.WITHDRAWN.value:
                        resurrected.append(a.session_id)
                    continue
                if row is not None and row.status == BoardRowStatus.ON_BOARD.value:
                    # Authoritative planner/refill assignment wins; roster is observation only.
                    continue

            result = RosterIngestResult(
                roster_id=roster.roster_id,
                stale=False,
                reason_code=ReasonCode.OK.value if not rejected else ReasonCode.STALE_SCHEDULE_REJECTED.value,
                revision=roster.revision,
                as_of_ts=roster.as_of_ts,
                rejected_session_ids=tuple(dict.fromkeys(rejected_ids)),
                rejected_assignments=tuple(rejected),
                resurrected_session_ids=(),
                observed_session_ids=tuple(observed),
                detail=(
                    "fresh roster validated; authoritative board assignments are unchanged"
                    if not rejected
                    else "some roster assignments blocked by withdrawal/inactive-GM guards"
                ),
            )
            self._roster_results.append(result)
            self._event("roster_guarded", **result.to_dict())
            return result

    # ------------------------------------------------------------- metrics/audit

    def _theme_candidates(self, rows: Sequence[_RowState]) -> list[ThemeCandidate]:
        return [
            ThemeCandidate(
                session_id=row.session.session_id,
                room_id=row.session.room_id or row.session.session_id,
                title=row.session.title or row.session.session_id,
                theme=row.session.theme,
                branch_id=row.session.branch_id,
                horror_level=row.session.horror_level,
                utility_score=row.session.utility_score,
                relevance_label=row.session.relevance_label,
                tags=row.session.tags,
            )
            for row in rows
        ]

    def ordered_on_board_rows(self) -> list[_RowState]:
        rows = [r for r in self._rows.values() if r.status == BoardRowStatus.ON_BOARD.value]
        rows.sort(key=lambda r: (int(r.session.rank), r.session.session_id))
        return rows

    def snapshot_metrics(self, snapshot_name: str, *, top_k: int | None = None) -> dict[str, Any]:
        """Capture diversity metrics for the current board order (e.g. pre-replacement)."""
        with self._lock:
            k = int(top_k or self._top_k)
            rows = self.ordered_on_board_rows()
            candidates = self._theme_candidates(rows)
            metrics = self._theme.evaluate_metrics(candidates, candidates, top_k=k)
            snap = {
                "session_ids": [r.session.session_id for r in rows],
                "metrics": metrics.to_dict(),
            }
            self._metric_snapshots[snapshot_name] = snap
            return snap

    def recompute_theme_audit(
        self,
        *,
        request_id: str | None = None,
        player_id: str | None = None,
        top_k: int | None = None,
        created_at: int | None = None,
        snapshot_name: str = "after_batches_pre_withdrawal",
    ) -> ThemeSpreadAudit:
        """Recompute theme-spread gain from the post-refill final board and persist trace."""
        with self._lock:
            k = int(top_k or self._top_k)
            rows = self.ordered_on_board_rows()
            final_ids = tuple(r.session.session_id for r in rows)
            candidates = self._theme_candidates(rows)

            final_metrics = self._theme.evaluate_metrics(candidates, candidates, top_k=k)

            score_by_id: dict[str, float] = {
                r.session.session_id: (
                    r.session.raw_score if r.session.raw_score is not None
                    else r.session.utility_score
                )
                for r in rows
            }
            raw_order = sorted(
                candidates,
                key=lambda c: (-score_by_id.get(c.session_id, 0.0), c.session_id),
            )
            raw_metrics = self._theme.evaluate_metrics(raw_order, candidates, top_k=k)

            mmr_plan = self._theme.rerank(candidates, top_k=k)
            mmr_metrics = mmr_plan.metrics

            before_snap = self._metric_snapshots.get(snapshot_name)
            if before_snap is not None:
                before_metrics = before_snap["metrics"]
                before_ild = float(before_metrics.get("ild_score", 0.0))
                before_ndcg = float(before_metrics.get("ndcg_at_k", 0.0))
                before_ids = tuple(before_snap.get("session_ids", ()))
                before_payload = {
                    "session_ids": list(before_ids),
                    "metrics": before_metrics,
                }
            else:
                before_ild = final_metrics.ild_score
                before_ndcg = final_metrics.ndcg_at_k
                before_payload = {"session_ids": list(final_ids), "metrics": final_metrics.to_dict()}

            ild_gain = float(mmr_metrics.ild_score) - float(raw_metrics.ild_score)
            ndcg_gain = float(mmr_metrics.ndcg_at_k) - float(raw_metrics.ndcg_at_k)
            board_ild_gain = float(final_metrics.ild_score) - float(raw_metrics.ild_score)
            board_ndcg_gain = float(final_metrics.ndcg_at_k) - float(raw_metrics.ndcg_at_k)
            replacement_ild_delta = float(final_metrics.ild_score) - before_ild
            replacement_ndcg_delta = float(final_metrics.ndcg_at_k) - before_ndcg
            urgent_count = sum(1 for r in rows if r.urgent)

            audit_request_id = request_id or f"{self.request_id}-theme-audit"
            ablation = AblationDelta(
                raw_ndcg_at_k=raw_metrics.ndcg_at_k,
                reranked_ndcg_at_k=mmr_metrics.ndcg_at_k,
                raw_ild=raw_metrics.ild_score,
                reranked_ild=mmr_metrics.ild_score,
                carpool_urgent_promoted=urgent_count,
                ood_rejected_count=0,
                fatigue_suppressed_count=0,
            )
            trace = self._trace.record_trace(
                request_id=audit_request_id,
                edition_id=self._edition_id,
                config_hash=self._config_hash,
                player_id=player_id or self._player_id,
                candidate_count=len(self._sessions),
                selected_count=len(rows),
                ndcg_at_k=final_metrics.ndcg_at_k,
                ild_score=final_metrics.ild_score,
                invalidated_caches=(),
                ranked_session_ids=final_ids,
                reason_histogram=self._reason_hist(),
                ablation=ablation,
                created_at=int(created_at if created_at is not None else (self._query_ts or 0)),
            )

            audit = ThemeSpreadAudit(
                recomputed_after_replacement=True,
                top_k=k,
                spread_window=self._spread_window,
                audited_session_ids=final_ids,
                before_replacement=before_payload,
                raw_baseline=raw_metrics.to_dict(),
                final_board_order=final_metrics.to_dict(),
                mmr_recomputed=mmr_metrics.to_dict(),
                ild_gain=ild_gain,
                ndcg_gain=ndcg_gain,
                board_ild_gain=board_ild_gain,
                board_ndcg_gain=board_ndcg_gain,
                replacement_ild_delta=replacement_ild_delta,
                replacement_ndcg_delta=replacement_ndcg_delta,
                carpool_urgent_promoted=urgent_count,
                trace_id=trace.trace_id,
                edition_id=self._edition_id,
                config_hash=self._config_hash,
            )
            self._audit = audit
            self._event(
                "theme_audit_recomputed",
                trace_id=trace.trace_id,
                audited_session_ids=list(final_ids),
                ild_gain=round(ild_gain, 6),
                ndcg_gain=round(ndcg_gain, 6),
            )
            return audit

    def _reason_hist(self) -> dict[str, int]:
        hist: dict[str, int] = {}
        for row in self._rows.values():
            hist[row.reason_code] = hist.get(row.reason_code, 0) + 1
        for result in self._roster_results:
            hist[result.reason_code] = hist.get(result.reason_code, 0) + 1
        return hist

    # ------------------------------------------------------------- invariants

    def verify_invariants(self) -> dict[str, Any]:
        with self._lock:
            conflicts = self._ledger.all_conflicts()
            quota_violations: list[dict[str, Any]] = []
            for branch_id, quota in self._quotas.items():
                used = self._branch_active_count(branch_id)
                if used > int(quota):
                    quota_violations.append({"branch_id": branch_id, "used": used, "quota": quota})

            withdrawn_gm_on_board: list[str] = []
            for row in self._rows.values():
                if row.status != BoardRowStatus.ON_BOARD.value:
                    continue
                gm = self._gms.get(row.gm_id)
                if gm is not None and not gm.active:
                    withdrawn_gm_on_board.append(row.session.session_id)

            urgent_unarranged: list[str] = []
            for row in self._rows.values():
                if row.urgent and row.status != BoardRowStatus.ON_BOARD.value:
                    urgent_unarranged.append(row.session.session_id)

            tombstone_resurrected_by_stale: list[str] = []
            for sid, tomb in self._tombstones.items():
                row = self._rows.get(sid)
                if (
                    row is not None
                    and row.status == BoardRowStatus.ON_BOARD.value
                    and not tomb.refilled
                ):
                    tombstone_resurrected_by_stale.append(sid)

            ok = not (
                conflicts
                or quota_violations
                or withdrawn_gm_on_board
                or urgent_unarranged
                or tombstone_resurrected_by_stale
            )
            return {
                "ok": ok,
                "gm_time_conflicts": len(conflicts),
                "gm_conflict_pairs": list(conflicts),
                "quota_violations": quota_violations,
                "withdrawn_gm_on_board": withdrawn_gm_on_board,
                "urgent_unarranged": urgent_unarranged,
                "tombstone_resurrected": tombstone_resurrected_by_stale,
                "ledger_bookings": self._ledger.booking_count(),
            }

    def quota_snapshot(self) -> dict[str, dict[str, int]]:
        with self._lock:
            branches = sorted(set(self._quotas) | {r.session.branch_id for r in self._rows.values()})
            return {
                b: {
                    "quota": int(self._quotas.get(b, 0)),
                    "active_used": self._branch_active_count(b),
                    "free": max(0, int(self._quotas.get(b, 0)) - self._branch_active_count(b))
                    if b in self._quotas
                    else -1,
                }
                for b in branches
            }

    # ------------------------------------------------------------- result build

    def build_result(
        self,
        *,
        board_id: str | None = None,
        request_id: str | None = None,
        query_ts: int | None = None,
        audit: ThemeSpreadAudit | None = None,
    ) -> FinalBoardResult:
        with self._lock:
            bid = board_id or self.board_id
            rid = request_id or self.request_id
            qts = self._query_ts if query_ts is None else int(query_ts)

            on_board = self.ordered_on_board_rows()
            final_rows: list[FinalBoardRow] = []
            for idx, row in enumerate(on_board, start=1):
                s = row.session
                final_rows.append(
                    FinalBoardRow(
                        rank=idx,
                        session_id=s.session_id,
                        room_id=s.room_id or s.session_id,
                        title=s.title or s.session_id,
                        theme=s.theme,
                        branch_id=s.branch_id,
                        gm_id=row.gm_id,
                        original_gm_id=row.original_gm_id,
                        assignment_role=row.role,
                        status=row.status,
                        reason_code=row.reason_code,
                        moved=row.moved,
                        urgent=row.urgent,
                        kickoff_ts=s.kickoff_ts,
                        end_ts=s.end_ts,
                        duration_minutes=s.duration_minutes,
                        utility_score=s.utility_score,
                        raw_score=s.raw_score,
                        relevance_label=s.relevance_label,
                        batch_id=row.batch_id,
                    )
                )

            deferred_rows: list[FinalBoardRow] = []
            for row in self._rows.values():
                if row.status not in (BoardRowStatus.DEFERRED.value, BoardRowStatus.WITHDRAWN.value):
                    continue
                s = row.session
                deferred_rows.append(
                    FinalBoardRow(
                        rank=s.rank,
                        session_id=s.session_id,
                        room_id=s.room_id or s.session_id,
                        title=s.title or s.session_id,
                        theme=s.theme,
                        branch_id=s.branch_id,
                        gm_id=row.gm_id,
                        original_gm_id=row.original_gm_id,
                        assignment_role=row.role,
                        status=row.status,
                        reason_code=row.reason_code,
                        moved=row.moved,
                        urgent=row.urgent,
                        kickoff_ts=s.kickoff_ts,
                        end_ts=s.end_ts,
                        duration_minutes=s.duration_minutes,
                        utility_score=s.utility_score,
                        raw_score=s.raw_score,
                        relevance_label=s.relevance_label,
                        batch_id=row.batch_id,
                    )
                )
            deferred_rows.sort(key=lambda r: (r.rank, r.session_id))

            assignments = tuple(
                AssignmentRecord(
                    session_id=row.session.session_id,
                    gm_id=row.gm_id,
                    start_ts=row.session.start_ts,
                    end_ts=row.session.end_ts,
                    role=row.role,
                    reason_code=row.reason_code,
                    moved=row.moved,
                    original_gm_id=row.original_gm_id,
                    batch_id=row.batch_id,
                    urgent=row.urgent,
                )
                for row in on_board
            )

            published_kept = sum(
                1
                for sid in self._published_ids
                if (r := self._rows.get(sid)) is not None
                and r.status == BoardRowStatus.ON_BOARD.value
                and r.role == BoardAssignmentRole.PUBLISHED_KEPT.value
                and not r.moved
            )
            published_moved = sum(
                1
                for sid in self._published_ids
                if (r := self._rows.get(sid)) is not None and r.moved
            )
            refilled_count = sum(
                1 for r in self._rows.values() if r.role == BoardAssignmentRole.WITHDRAWAL_REFILL.value
            )
            conflict_moved = sum(
                1 for r in self._rows.values() if r.role == BoardAssignmentRole.CONFLICT_REASSIGNED.value
            )
            unresolved_count = sum(
                1 for w in self._withdrawal_results for _ in w.unresolved
            )

            return FinalBoardResult(
                board_id=bid,
                request_id=rid,
                query_ts=qts,
                final_board=tuple(final_rows),
                deferred_rows=tuple(deferred_rows),
                assignments=assignments,
                batch_results=tuple(self._batch_results.values()),
                withdrawal_results=tuple(self._withdrawal_results),
                roster_results=tuple(self._roster_results),
                replacement_scope=tuple(self._scope),
                published_board_ids=tuple(sorted(self._published_ids)),
                displacement={
                    "published_total": len(self._published_ids),
                    "published_kept_unmoved": published_kept,
                    "published_moved": published_moved,
                    "conflict_reassigned_new_sessions": conflict_moved,
                    "withdrawal_refilled": refilled_count,
                    "withdrawal_unresolved": unresolved_count,
                    "scope_items_total": len(self._scope),
                },
                quota_snapshot=self.quota_snapshot(),
                invariants=self.verify_invariants(),
                audit=audit or self._audit,
                events=tuple(self._events),
                policy_stamp={"edition_id": self._edition_id, "config_hash": self._config_hash},
            )

    # ------------------------------------------------------------- introspection

    def ledger_snapshot(self) -> dict[str, list[dict[str, object]]]:
        return self._ledger.snapshot()

    def rows_by_session(self) -> dict[str, _RowState]:
        return dict(self._rows)


def replace_result_idempotent(result: BatchPublishResult) -> BatchPublishResult:
    """Return a replay receipt flagged as idempotent."""
    return replace(result, cache_or_idempotent=True)
