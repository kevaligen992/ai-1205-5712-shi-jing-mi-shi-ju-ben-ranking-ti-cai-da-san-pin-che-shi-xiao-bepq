"""Public contracts for carpool booking windows, rule arbitration, and urgency boosts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CarpoolRuleCandidate:
    """Operational rule matched against a carpool session before arbitration."""

    rule_id: str
    rule_kind: str
    boost_delta: float = 0.0
    blocks_booking: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_kind": self.rule_kind,
            "boost_delta": round(self.boost_delta, 4),
            "blocks_booking": self.blocks_booking,
            "note": self.note,
        }


@dataclass(frozen=True)
class CarpoolSessionSnapshot:
    """Session carpool state at query_ts."""

    session_id: str
    open_ts: int
    kickoff_ts: int
    query_ts: int
    min_party: int
    max_party: int
    current_players: int
    party_size: int
    matched_rules: tuple[CarpoolRuleCandidate, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class CarpoolDecision:
    """Arbitrated carpool eligibility, urgency boost, and conflict report."""

    session_id: str
    edition_id: str
    config_hash: str
    is_bookable: bool
    in_booking_window: bool
    minutes_to_kickoff: float
    seats_needed_to_form: int
    urgency_boost: float
    winning_rule: str
    overridden_rules: tuple[str, ...]
    reason_code: str
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "is_bookable": self.is_bookable,
            "in_booking_window": self.in_booking_window,
            "minutes_to_kickoff": round(self.minutes_to_kickoff, 2),
            "seats_needed_to_form": self.seats_needed_to_form,
            "urgency_boost": round(self.urgency_boost, 6),
            "winning_rule": self.winning_rule,
            "overridden_rules": list(self.overridden_rules),
            "reason_code": self.reason_code,
            "cache_hit": self.cache_hit,
        }
