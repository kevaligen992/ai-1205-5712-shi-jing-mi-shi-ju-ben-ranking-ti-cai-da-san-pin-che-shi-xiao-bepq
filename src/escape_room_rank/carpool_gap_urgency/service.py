"""Public facade service for carpool urgency boosting with version-keyed cache."""

from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from escape_room_rank.core import canonical_hash

from .contracts import CarpoolDecision, CarpoolRuleCandidate, CarpoolSessionSnapshot
from .gap_urgency import arbitrate_carpool_rules, compute_carpool_urgency_score, evaluate_booking_window


class CarpoolGapUrgencyService:
    """Evaluates carpool window bounds & urgency with (edition_id, config_hash) cache invalidation."""

    def __init__(
        self,
        edition_id: str = "default",
        config_hash: str = "0000000000000000",
        needs_one_boost: float = 1.85,
        urgent_minutes: int = 45,
    ) -> None:
        self._edition_id = edition_id
        self._config_hash = config_hash
        self._needs_one_boost = needs_one_boost
        self._urgent_minutes = urgent_minutes
        self._cache: dict[tuple[str, str, str, str], CarpoolDecision] = {}
        self.invalidation_count = 0

    @property
    def policy_stamp(self) -> tuple[str, str]:
        return (self._edition_id, self._config_hash)

    def sync_policy(
        self,
        edition_id: str,
        config_hash: str,
        needs_one_boost: float,
        urgent_minutes: int,
    ) -> bool:
        """Invalidate cached carpool boosts if policy edition_id or config_hash changed."""
        changed = (edition_id != self._edition_id) or (config_hash != self._config_hash)
        self._edition_id = edition_id
        self._config_hash = config_hash
        self._needs_one_boost = needs_one_boost
        self._urgent_minutes = urgent_minutes
        if changed:
            self._cache.clear()
            self.invalidation_count += 1
        return changed

    def evaluate_session(self, snapshot: CarpoolSessionSnapshot) -> CarpoolDecision:
        sig = canonical_hash(
            {
                "open": snapshot.open_ts,
                "kickoff": snapshot.kickoff_ts,
                "query": snapshot.query_ts,
                "cur": snapshot.current_players,
                "party": snapshot.party_size,
                "rules": [r.to_dict() for r in snapshot.matched_rules],
            }
        )
        key = (self._edition_id, self._config_hash, snapshot.session_id, sig)
        cached = self._cache.get(key)
        if cached is not None:
            return replace(cached, cache_hit=True)

        decision = compute_carpool_urgency_score(
            snapshot=snapshot,
            edition_id=self._edition_id,
            config_hash=self._config_hash,
            needs_one_boost=self._needs_one_boost,
            urgent_minutes=self._urgent_minutes,
        )
        self._cache[key] = decision
        return decision

    def evaluate_batch(self, snapshots: Sequence[CarpoolSessionSnapshot]) -> list[CarpoolDecision]:
        return [self.evaluate_session(s) for s in snapshots]

    def check_window(self, open_ts: int, kickoff_ts: int, query_ts: int) -> tuple[bool, float]:
        return evaluate_booking_window(open_ts, kickoff_ts, query_ts)

    def arbitrate(self, rules: Sequence[CarpoolRuleCandidate]) -> tuple[CarpoolRuleCandidate, tuple[str, ...]]:
        return arbitrate_carpool_rules(rules)

    def cache_size(self) -> int:
        return len(self._cache)
