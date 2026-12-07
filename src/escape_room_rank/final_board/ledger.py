"""Thread-safe shared GM time-slot ledger.

All batch publishes and withdrawal refills of one final-board coordinator share
a single ledger. The ledger enforces the hard invariant that one host cannot be
committed to two sessions whose half-open intervals ``[start, end)`` overlap,
even when two batches are published concurrently from different threads.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass


def intervals_overlap(start_a: int, end_a: int, start_b: int, end_b: int) -> bool:
    """Half-open interval overlap: back-to-back bookings (end == start) are free."""
    return not (end_a <= start_b or start_a >= end_b)


@dataclass(frozen=True)
class LedgerBooking:
    session_id: str
    start_ts: int
    end_ts: int


class GmScheduleLedger:
    """Per-GM committed intervals with an atomic check-and-commit primitive."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._bookings: dict[str, list[LedgerBooking]] = {}
        self._session_gm: dict[str, str] = {}

    def can_assign(
        self,
        gm_id: str,
        start_ts: int,
        end_ts: int,
        *,
        exclude_session_id: str | None = None,
    ) -> bool:
        """Return True when ``gm_id`` has no overlapping committed booking."""
        with self._lock:
            for booking in self._bookings.get(gm_id, []):
                if exclude_session_id is not None and booking.session_id == exclude_session_id:
                    continue
                if intervals_overlap(start_ts, end_ts, booking.start_ts, booking.end_ts):
                    return False
            return True

    def conflicting_booking(
        self,
        gm_id: str,
        start_ts: int,
        end_ts: int,
        *,
        exclude_session_id: str | None = None,
    ) -> LedgerBooking | None:
        """Return the first overlapping booking (used to explain the scope)."""
        with self._lock:
            for booking in self._bookings.get(gm_id, []):
                if exclude_session_id is not None and booking.session_id == exclude_session_id:
                    continue
                if intervals_overlap(start_ts, end_ts, booking.start_ts, booking.end_ts):
                    return booking
            return None

    def commit(self, session_id: str, gm_id: str, start_ts: int, end_ts: int) -> None:
        """Atomically reserve an interval; raises RuntimeError on double booking."""
        with self._lock:
            if session_id in self._session_gm:
                raise RuntimeError(f"session {session_id!r} already committed in ledger")
            clash = self.conflicting_booking(gm_id, start_ts, end_ts)
            if clash is not None:
                raise RuntimeError(
                    f"GM {gm_id} double-booked: {session_id} overlaps {clash.session_id}"
                )
            self._bookings.setdefault(gm_id, []).append(
                LedgerBooking(session_id=session_id, start_ts=int(start_ts), end_ts=int(end_ts))
            )
            self._session_gm[session_id] = gm_id

    def release_session(self, session_id: str) -> str | None:
        """Remove a session's booking (used by GM withdrawal). Returns the GM id."""
        with self._lock:
            gm_id = self._session_gm.pop(session_id, None)
            if gm_id is None:
                return None
            self._bookings[gm_id] = [
                b for b in self._bookings.get(gm_id, []) if b.session_id != session_id
            ]
            return gm_id

    def gm_for_session(self, session_id: str) -> str | None:
        with self._lock:
            return self._session_gm.get(session_id)

    def sessions_of_gm(self, gm_id: str) -> tuple[str, ...]:
        with self._lock:
            return tuple(b.session_id for b in self._bookings.get(gm_id, []))

    def all_conflicts(self) -> tuple[dict[str, object], ...]:
        """Scan every GM for overlapping intervals (invariant verification)."""
        conflicts: list[dict[str, object]] = []
        with self._lock:
            for gm_id, bookings in sorted(self._bookings.items()):
                ordered = sorted(bookings, key=lambda b: (b.start_ts, b.session_id))
                for i in range(len(ordered)):
                    for j in range(i + 1, len(ordered)):
                        a, b = ordered[i], ordered[j]
                        if intervals_overlap(a.start_ts, a.end_ts, b.start_ts, b.end_ts):
                            conflicts.append(
                                {
                                    "gm_id": gm_id,
                                    "session_ids": (a.session_id, b.session_id),
                                    "intervals": ((a.start_ts, a.end_ts), (b.start_ts, b.end_ts)),
                                }
                            )
            return tuple(conflicts)

    def snapshot(self) -> dict[str, list[dict[str, object]]]:
        with self._lock:
            return {
                gm_id: [
                    {"session_id": b.session_id, "start_ts": b.start_ts, "end_ts": b.end_ts}
                    for b in sorted(bookings, key=lambda b: (b.start_ts, b.session_id))
                ]
                for gm_id, bookings in sorted(self._bookings.items())
            }

    def booking_count(self) -> int:
        with self._lock:
            return len(self._session_gm)
