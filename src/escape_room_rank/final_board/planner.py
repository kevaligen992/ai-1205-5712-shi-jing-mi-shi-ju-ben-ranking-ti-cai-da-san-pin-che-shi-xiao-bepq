"""Deterministic planning primitives for host arrangement and substitution scope.

The planner is pure apart from the shared ledger it queries. Conflict resolution
is deliberately *minimal-scope*: an already committed/published booking is never
evicted; only the session that cannot use its preferred host is moved to the
best suitable backup. The set of moved sessions is the system-decided
``ReplacementScopeItem`` list.
"""

from __future__ import annotations

import math
from typing import Sequence

from escape_room_rank.core import ReasonCode

from .contracts import BoardSession, GmProfile, ReplacementScopeItem
from .ledger import GmScheduleLedger


DEFAULT_URGENT_MINUTES = 45


def session_interval(session: BoardSession) -> tuple[int, int]:
    return session.start_ts, session.end_ts


def is_gap_one_urgent(
    session: BoardSession,
    *,
    query_ts: int | None,
    urgent_minutes: int = DEFAULT_URGENT_MINUTES,
) -> bool:
    """Mirror M2's half-open ``[open_ts, kickoff_ts)`` needs-one urgency rule.

    A session is urgent when the joining party can fill the single missing seat
    and the kickoff is within the urgent decay window. An explicit
    ``session.urgent`` override always wins (scenario authors may set it).
    """
    if session.urgent is not None:
        return bool(session.urgent)
    if query_ts is None:
        query_ts = session.query_ts
    if query_ts is None or session.kickoff_ts <= session.open_ts:
        return False
    in_window = session.open_ts <= int(query_ts) < session.kickoff_ts
    if not in_window:
        return False
    seats_remaining = max(0, session.max_party - session.current_players)
    seats_needed = max(0, session.min_party - session.current_players)
    party_size = max(1, int(session.party_size))
    if seats_remaining < party_size:
        return False
    minutes_left = (session.kickoff_ts - int(query_ts)) / 60.0
    return seats_needed == 1 and minutes_left <= float(urgent_minutes)


def urgency_boost(session: BoardSession, query_ts: int | None, boost: float = 1.85,
                  urgent_minutes: int = DEFAULT_URGENT_MINUTES) -> float:
    """Same exponential decay as ``carpool_gap_urgency`` for audit/reporting."""
    if not is_gap_one_urgent(session, query_ts=query_ts, urgent_minutes=urgent_minutes):
        return 0.0
    q = query_ts if query_ts is not None else session.query_ts
    if q is None:
        return boost
    minutes_left = max(0.0, (session.kickoff_ts - int(q)) / 60.0)
    return boost * math.exp(-0.5 * minutes_left / max(float(urgent_minutes), 1.0))


def gm_eligible(gm: GmProfile, session: BoardSession) -> bool:
    """A host is eligible when active, branch-covered and theme-qualified."""
    if not gm.active:
        return False
    if session.branch_id not in gm.branches():
        return False
    if gm.themes and session.theme not in gm.themes:
        return False
    return True


def substitute_fit(gm: GmProfile, session: BoardSession) -> float:
    """Deterministic suitability score; higher is better.

    Rating dominates; exact home-branch and exact-theme qualification add small
    tie-breaking bonuses so the ranking is stable and explainable.
    """
    score = float(gm.rating)
    if gm.branch_id == session.branch_id:
        score += 0.25
    if gm.themes and session.theme in gm.themes:
        score += 0.15
    return score


def rank_substitutes(
    gms: Sequence[GmProfile],
    session: BoardSession,
    ledger: GmScheduleLedger,
    *,
    exclude_gm_ids: Sequence[str] = (),
) -> list[tuple[GmProfile, float]]:
    """Return eligible, time-free backup hosts sorted by fit then gm_id."""
    excluded = set(exclude_gm_ids)
    start, end = session_interval(session)
    candidates: list[tuple[GmProfile, float]] = []
    for gm in gms:
        if gm.gm_id in excluded or not gm_eligible(gm, session):
            continue
        if not ledger.can_assign(gm.gm_id, start, end):
            continue
        candidates.append((gm, substitute_fit(gm, session)))
    candidates.sort(key=lambda item: (-item[1], item[0].gm_id))
    return candidates


def choose_host(
    session: BoardSession,
    gms_by_id: dict[str, GmProfile],
    ledger: GmScheduleLedger,
    *,
    trigger: str,
    reason_prefix: str,
    exclude_gm_ids: Sequence[str] = (),
) -> tuple[str | None, float, ReplacementScopeItem | None, dict[str, object] | None]:
    """Choose the preferred host or the best minimal-scope substitute.

    Returns ``(gm_id, fit_score, scope_item_or_None, conflict_detail_or_None)``.
    A ``scope_item`` is produced whenever the chosen host differs from the
    session's roster-preferred host.
    """
    start, end = session_interval(session)
    preferred_id = session.preferred_host()
    preferred = gms_by_id.get(preferred_id) if preferred_id else None

    if preferred is not None and preferred.gm_id not in set(exclude_gm_ids) and gm_eligible(
        preferred, session
    ) and ledger.can_assign(preferred.gm_id, start, end):
        return preferred.gm_id, substitute_fit(preferred, session), None, None

    conflict_detail: dict[str, object] | None = None
    from_gm = preferred_id
    if preferred is not None:
        clash = ledger.conflicting_booking(preferred.gm_id, start, end)
        if clash is not None:
            conflict_detail = {
                "gm_id": preferred.gm_id,
                "session_id": session.session_id,
                "overlaps_with_session_id": clash.session_id,
                "interval": [start, end],
                "occupied_interval": [clash.start_ts, clash.end_ts],
                "reason_code": ReasonCode.GM_SLOT_CONFLICT.value,
            }
        elif not preferred.active:
            conflict_detail = {
                "gm_id": preferred.gm_id,
                "session_id": session.session_id,
                "reason_code": ReasonCode.GM_WITHDRAWN.value,
                "detail": "preferred host is inactive/withdrawn",
            }
        else:
            conflict_detail = {
                "gm_id": preferred.gm_id,
                "session_id": session.session_id,
                "reason_code": ReasonCode.NO_SUITABLE_SUBSTITUTE.value,
                "detail": "preferred host ineligible for branch/theme",
            }

    backups = rank_substitutes(gms_by_id.values(), session, ledger, exclude_gm_ids=exclude_gm_ids)
    if not backups:
        return None, 0.0, None, conflict_detail or {
            "session_id": session.session_id,
            "reason_code": ReasonCode.NO_SUITABLE_SUBSTITUTE.value,
        }

    chosen, fit = backups[0]
    scope = ReplacementScopeItem(
        session_id=session.session_id,
        branch_id=session.branch_id,
        from_gm_id=from_gm,
        to_gm_id=chosen.gm_id,
        trigger=trigger,
        reason=(
            f"{reason_prefix}: preferred host {from_gm} unavailable; "
            f"system selected best eligible backup {chosen.gm_id} (fit={fit:.3f})"
        ),
        fit_score=fit,
        occupied_by_session_id=str(
            (conflict_detail or {}).get("overlaps_with_session_id", "") or ""
        ),
    )
    return chosen.gm_id, fit, scope, conflict_detail
