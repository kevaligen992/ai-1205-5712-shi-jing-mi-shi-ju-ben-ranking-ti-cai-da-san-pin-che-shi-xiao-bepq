"""Half-open carpool booking window check and deterministic rule priority arbitration."""

from __future__ import annotations

import math
from typing import Sequence

from escape_room_rank.core import ReasonCode

from .contracts import CarpoolDecision, CarpoolRuleCandidate, CarpoolSessionSnapshot

# Higher integer = higher precedence regardless of caller rule input ordering
RULE_PRIORITY_TABLE: dict[str, int] = {
    "MAINTENANCE_LOCK": 100,
    "NO_GM_HOLD": 90,
    "VIP_LOCKOUT": 80,
    "NEEDS_ONE_BOOST": 60,
    "EARLY_BIRD_BONUS": 40,
    "STANDARD_OPEN": 10,
}


def evaluate_booking_window(open_ts: int, kickoff_ts: int, query_ts: int) -> tuple[bool, float]:
    """Check half-open [open_ts, kickoff_ts) booking interval without boundary overlap."""
    if kickoff_ts <= open_ts:
        return False, 0.0
    in_window = open_ts <= query_ts < kickoff_ts
    minutes_left = (kickoff_ts - query_ts) / 60.0
    return in_window, max(0.0, minutes_left)


def arbitrate_carpool_rules(
    rules: Sequence[CarpoolRuleCandidate],
) -> tuple[CarpoolRuleCandidate, tuple[str, ...]]:
    """Select deterministic highest-priority rule independent of input ordering."""
    if not rules:
        default_rule = CarpoolRuleCandidate(
            rule_id="std-default",
            rule_kind="STANDARD_OPEN",
            boost_delta=0.0,
            blocks_booking=False,
        )
        return default_rule, ()

    ranked = sorted(
        rules,
        key=lambda r: (
            -RULE_PRIORITY_TABLE.get(r.rule_kind, 0),
            0 if r.blocks_booking else 1,
            -float(r.boost_delta),
            r.rule_id,
        ),
    )
    winner = ranked[0]
    overridden = tuple(f"{r.rule_kind}:{r.rule_id}" for r in ranked[1:])
    return winner, overridden


def compute_carpool_urgency_score(
    snapshot: CarpoolSessionSnapshot,
    edition_id: str,
    config_hash: str,
    needs_one_boost: float,
    urgent_minutes: int,
) -> CarpoolDecision:
    """Evaluate window bounds, arbitrate conflicting rules, and compute carpool-gap boost."""
    in_window, minutes_left = evaluate_booking_window(
        snapshot.open_ts,
        snapshot.kickoff_ts,
        snapshot.query_ts,
    )
    seats_remaining = max(0, snapshot.max_party - snapshot.current_players)
    seats_needed_to_form = max(0, snapshot.min_party - snapshot.current_players)

    rules = list(snapshot.matched_rules)
    if not any(r.rule_kind == "STANDARD_OPEN" for r in rules):
        rules.append(
            CarpoolRuleCandidate(rule_id="std-open", rule_kind="STANDARD_OPEN", boost_delta=0.0)
        )

    # Automatically synthesize NEEDS_ONE_BOOST rule when session needs 1 party/player & nears kickoff
    fits_party = seats_remaining >= snapshot.party_size and snapshot.party_size > 0
    is_needs_one = (
        in_window
        and fits_party
        and (seats_needed_to_form == 1 or seats_remaining == snapshot.party_size)
        and minutes_left <= float(urgent_minutes)
    )
    if is_needs_one and not any(r.rule_kind == "NEEDS_ONE_BOOST" for r in rules):
        decay = math.exp(-0.5 * (minutes_left / max(float(urgent_minutes), 1.0)))
        rules.append(
            CarpoolRuleCandidate(
                rule_id="auto-needs-one",
                rule_kind="NEEDS_ONE_BOOST",
                boost_delta=needs_one_boost * decay,
                blocks_booking=False,
                note=f"minutes_left={minutes_left:.1f}",
            )
        )

    winner, overridden = arbitrate_carpool_rules(rules)

    if not in_window:
        return CarpoolDecision(
            session_id=snapshot.session_id,
            edition_id=edition_id,
            config_hash=config_hash,
            is_bookable=False,
            in_booking_window=False,
            minutes_to_kickoff=minutes_left,
            seats_needed_to_form=seats_needed_to_form,
            urgency_boost=0.0,
            winning_rule=winner.rule_kind,
            overridden_rules=overridden,
            reason_code=ReasonCode.OUTSIDE_WINDOW.value,
        )

    if winner.blocks_booking or winner.rule_kind in {"MAINTENANCE_LOCK", "NO_GM_HOLD", "VIP_LOCKOUT"}:
        code_map = {
            "MAINTENANCE_LOCK": ReasonCode.MAINTENANCE_LOCK.value,
            "NO_GM_HOLD": ReasonCode.NO_GM_HOLD.value,
            "VIP_LOCKOUT": ReasonCode.VIP_LOCKOUT.value,
        }
        return CarpoolDecision(
            session_id=snapshot.session_id,
            edition_id=edition_id,
            config_hash=config_hash,
            is_bookable=False,
            in_booking_window=True,
            minutes_to_kickoff=minutes_left,
            seats_needed_to_form=seats_needed_to_form,
            urgency_boost=0.0,
            winning_rule=winner.rule_kind,
            overridden_rules=overridden,
            reason_code=code_map.get(winner.rule_kind, ReasonCode.MAINTENANCE_LOCK.value),
        )

    if not fits_party:
        return CarpoolDecision(
            session_id=snapshot.session_id,
            edition_id=edition_id,
            config_hash=config_hash,
            is_bookable=False,
            in_booking_window=True,
            minutes_to_kickoff=minutes_left,
            seats_needed_to_form=seats_needed_to_form,
            urgency_boost=0.0,
            winning_rule=winner.rule_kind,
            overridden_rules=overridden,
            reason_code=ReasonCode.OUTSIDE_WINDOW.value,
        )

    boost = float(winner.boost_delta)
    if winner.rule_kind == "NEEDS_ONE_BOOST" and boost <= 0.0:
        decay = math.exp(-0.5 * (minutes_left / max(float(urgent_minutes), 1.0)))
        boost = needs_one_boost * decay

    reason = (
        ReasonCode.NEEDS_ONE_BOOST.value
        if winner.rule_kind == "NEEDS_ONE_BOOST"
        else (
            ReasonCode.EARLY_BIRD_BONUS.value
            if winner.rule_kind == "EARLY_BIRD_BONUS"
            else ReasonCode.OK.value
        )
    )
    return CarpoolDecision(
        session_id=snapshot.session_id,
        edition_id=edition_id,
        config_hash=config_hash,
        is_bookable=True,
        in_booking_window=True,
        minutes_to_kickoff=minutes_left,
        seats_needed_to_form=seats_needed_to_form,
        urgency_boost=boost,
        winning_rule=winner.rule_kind,
        overridden_rules=overridden,
        reason_code=reason,
    )
