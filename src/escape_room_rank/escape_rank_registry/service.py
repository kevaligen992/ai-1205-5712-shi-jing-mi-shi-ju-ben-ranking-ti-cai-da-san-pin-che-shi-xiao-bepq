"""Public facade service for versioned escape ranking policies and propagation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from escape_room_rank.core import open_wal_connection

from .contracts import PolicyActivationReceipt, PolicyEdition, PolicyEditionStamp, PolicyPatchRequest
from .rank_wal import (
    bootstrap_policy_edition,
    list_policy_history,
    publish_policy_edition,
    read_active_policy,
    rollback_policy_edition,
)


class EscapeRankRegistryService:
    """Manages versioned ranking policies and emits (edition_id, config_hash) stamps."""

    def __init__(self, db_path: str | Path | None = None, seed_config: dict[str, Any] | None = None) -> None:
        self._db_path = db_path
        self._seed_config = seed_config
        self._active = bootstrap_policy_edition(db_path, seed_config=seed_config)

    @property
    def db_path(self) -> str | Path | None:
        return self._db_path

    def current_edition(self) -> PolicyEdition:
        self._active = read_active_policy(self._db_path)
        return self._active

    def current_stamp(self) -> PolicyEditionStamp:
        return self.current_edition().stamp()

    def publish_update(self, patch: PolicyPatchRequest) -> PolicyActivationReceipt:
        receipt = publish_policy_edition(self._db_path, patch)
        self._active = receipt.active_edition
        return receipt

    def rollback(self, target_edition_id: str, timestamp: int = 1733400600) -> PolicyActivationReceipt:
        receipt = rollback_policy_edition(self._db_path, target_edition_id, timestamp=timestamp)
        self._active = receipt.active_edition
        return receipt

    def history(self) -> list[dict[str, Any]]:
        return [edition.to_dict() for edition in list_policy_history(self._db_path)]

    def propagation_events(self, limit: int = 20) -> list[dict[str, Any]]:
        with open_wal_connection(self._db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM policy_propagation_log ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "from_edition": r["from_edition"],
                "to_edition": r["to_edition"],
                "to_hash": r["to_hash"],
                "invalidated_modules": json.loads(r["invalidated_modules_json"]),
                "reason": r["reason"],
                "created_at": int(r["created_at"]),
            }
            for r in rows
        ]
