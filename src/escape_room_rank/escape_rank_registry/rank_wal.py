"""SQLite WAL versioned policy storage and optimistic edition transitions."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from escape_room_rank.core import (
    ReasonCode,
    StalePolicyError,
    ValidationError,
    canonical_hash,
    open_wal_connection,
)

from .contracts import PolicyActivationReceipt, PolicyEdition, PolicyPatchRequest

DEFAULT_THEME_WEIGHTS: dict[str, float] = {
    "Horror": 1.0,
    "Mystery": 1.05,
    "Mechanism": 1.0,
    "Emotional": 0.95,
    "SciFi": 1.02,
}

DEFAULT_BRANCH_BUDGETS: dict[str, int] = {
    "branch_jing_an": 12,
    "branch_xuhui": 10,
    "branch_huangpu": 8,
}

DOWNSTREAM_CACHE_MODULES: tuple[str, ...] = (
    "carpool_gap_urgency",
    "theme_sliding_spread",
    "gm_slot_quota",
)


def _hashable_policy_body(body: dict[str, Any]) -> dict[str, Any]:
    return {
        "theme_spread_window": int(body["theme_spread_window"]),
        "mmr_lambda": round(float(body["mmr_lambda"]), 6),
        "carpool_needs_one_boost": round(float(body["carpool_needs_one_boost"]), 6),
        "carpool_urgent_minutes": int(body["carpool_urgent_minutes"]),
        "thrill_temperature": round(float(body["thrill_temperature"]), 6),
        "ood_distance_threshold": round(float(body["ood_distance_threshold"]), 6),
        "ood_energy_threshold": round(float(body["ood_energy_threshold"]), 6),
        "fatigue_half_life_hours": round(float(body["fatigue_half_life_hours"]), 6),
        "ips_clip_min": round(float(body["ips_clip_min"]), 6),
        "top_k": int(body["top_k"]),
        "theme_weights": {k: round(float(v), 6) for k, v in sorted(body["theme_weights"].items())},
        "branch_slot_budgets": {k: int(v) for k, v in sorted(body["branch_slot_budgets"].items())},
    }


def validate_policy_body(body: dict[str, Any]) -> dict[str, Any]:
    """Validate parameter domains before committing a policy edition."""
    window = int(body.get("theme_spread_window", 3))
    if window < 1 or window > 10:
        raise ValidationError("INVALID_WINDOW", f"theme_spread_window must be in [1, 10], got {window}")
    mmr_lambda = float(body.get("mmr_lambda", 0.68))
    if not (0.0 <= mmr_lambda <= 1.0):
        raise ValidationError("INVALID_LAMBDA", f"mmr_lambda must be in [0, 1], got {mmr_lambda}")
    boost = float(body.get("carpool_needs_one_boost", 1.85))
    if boost < 0.0 or boost > 10.0:
        raise ValidationError("INVALID_BOOST", f"carpool_needs_one_boost out of range: {boost}")
    urgent_mins = int(body.get("carpool_urgent_minutes", 45))
    if urgent_mins < 5 or urgent_mins > 240:
        raise ValidationError("INVALID_URGENT_MIN", f"carpool_urgent_minutes must be in [5, 240], got {urgent_mins}")
    temp = float(body.get("thrill_temperature", 1.35))
    if temp <= 0.05 or temp > 20.0:
        raise ValidationError("INVALID_TEMPERATURE", f"thrill_temperature must be in (0.05, 20], got {temp}")
    ips_clip = float(body.get("ips_clip_min", 0.12))
    if not (0.01 <= ips_clip <= 1.0):
        raise ValidationError("INVALID_IPS_CLIP", f"ips_clip_min must be in [0.01, 1.0], got {ips_clip}")
    top_k = int(body.get("top_k", 10))
    if top_k < 1 or top_k > 100:
        raise ValidationError("INVALID_TOP_K", f"top_k must be in [1, 100], got {top_k}")
    return {
        "theme_spread_window": window,
        "mmr_lambda": mmr_lambda,
        "carpool_needs_one_boost": boost,
        "carpool_urgent_minutes": urgent_mins,
        "thrill_temperature": temp,
        "ood_distance_threshold": float(body.get("ood_distance_threshold", 3.4)),
        "ood_energy_threshold": float(body.get("ood_energy_threshold", -0.8)),
        "fatigue_half_life_hours": max(1.0, float(body.get("fatigue_half_life_hours", 36.0))),
        "ips_clip_min": ips_clip,
        "top_k": top_k,
        "theme_weights": dict(body.get("theme_weights") or DEFAULT_THEME_WEIGHTS),
        "branch_slot_budgets": dict(body.get("branch_slot_budgets") or DEFAULT_BRANCH_BUDGETS),
    }


def _row_to_edition(row: sqlite3.Row) -> PolicyEdition:
    payload = json.loads(row["payload_json"])
    return PolicyEdition(
        edition_id=row["edition_id"],
        config_hash=row["config_hash"],
        version_seq=int(row["version_seq"]),
        status=row["status"],
        theme_spread_window=int(payload["theme_spread_window"]),
        mmr_lambda=float(payload["mmr_lambda"]),
        carpool_needs_one_boost=float(payload["carpool_needs_one_boost"]),
        carpool_urgent_minutes=int(payload["carpool_urgent_minutes"]),
        thrill_temperature=float(payload["thrill_temperature"]),
        ood_distance_threshold=float(payload["ood_distance_threshold"]),
        ood_energy_threshold=float(payload["ood_energy_threshold"]),
        fatigue_half_life_hours=float(payload["fatigue_half_life_hours"]),
        ips_clip_min=float(payload["ips_clip_min"]),
        top_k=int(payload["top_k"]),
        theme_weights={str(k): float(v) for k, v in payload["theme_weights"].items()},
        branch_slot_budgets={str(k): int(v) for k, v in payload["branch_slot_budgets"].items()},
        created_at=int(row["created_at"]),
    )


def bootstrap_policy_edition(
    db_path: str | Path | None,
    seed_config: dict[str, Any] | None = None,
    timestamp: int = 1733400000,
) -> PolicyEdition:
    """Initialize SQLite policy pointer if empty, otherwise return active edition."""
    with open_wal_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        ptr = conn.execute(
            "SELECT edition_id FROM active_policy_pointer WHERE slot_key = 'primary'"
        ).fetchone()
        if ptr is not None:
            row = conn.execute(
                "SELECT * FROM policy_editions WHERE edition_id = ?", (ptr["edition_id"],)
            ).fetchone()
            conn.execute("COMMIT")
            if row is not None:
                return _row_to_edition(row)

        raw = dict(seed_config or {})
        edition_id = str(raw.get("edition_id") or "2026w49-weekend-v1")
        body = validate_policy_body(raw)
        config_hash = canonical_hash(_hashable_policy_body(body))
        conn.execute(
            """
            INSERT OR REPLACE INTO policy_editions
                (edition_id, config_hash, version_seq, status, payload_json, created_at)
            VALUES (?, ?, 1, 'ACTIVE', ?, ?)
            """,
            (edition_id, config_hash, json.dumps(body, sort_keys=True), int(timestamp)),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO active_policy_pointer
                (slot_key, edition_id, config_hash, version_seq, updated_at)
            VALUES ('primary', ?, ?, 1, ?)
            """,
            (edition_id, config_hash, int(timestamp)),
        )
        row = conn.execute(
            "SELECT * FROM policy_editions WHERE edition_id = ?", (edition_id,)
        ).fetchone()
        conn.execute("COMMIT")
        assert row is not None
        return _row_to_edition(row)


def read_active_policy(db_path: str | Path | None) -> PolicyEdition:
    """Return currently active policy edition, bootstrapping defaults if uninitialized."""
    with open_wal_connection(db_path) as conn:
        ptr = conn.execute(
            "SELECT edition_id FROM active_policy_pointer WHERE slot_key = 'primary'"
        ).fetchone()
        if ptr is not None:
            row = conn.execute(
                "SELECT * FROM policy_editions WHERE edition_id = ?", (ptr["edition_id"],)
            ).fetchone()
            if row is not None:
                return _row_to_edition(row)
    return bootstrap_policy_edition(db_path)


def publish_policy_edition(
    db_path: str | Path | None,
    patch: PolicyPatchRequest,
) -> PolicyActivationReceipt:
    """Create and activate a new policy edition with optimistic concurrency check."""
    current = read_active_policy(db_path)
    if patch.expected_version_seq is not None and patch.expected_version_seq != current.version_seq:
        raise StalePolicyError(
            ReasonCode.STALE_POLICY_REJECTED.value,
            f"Expected version_seq {patch.expected_version_seq}, active is {current.version_seq}",
        )

    merged = current.to_dict()
    for field_name in (
        "theme_spread_window",
        "mmr_lambda",
        "carpool_needs_one_boost",
        "carpool_urgent_minutes",
        "thrill_temperature",
        "ood_distance_threshold",
        "ood_energy_threshold",
        "fatigue_half_life_hours",
        "ips_clip_min",
        "top_k",
        "theme_weights",
        "branch_slot_budgets",
    ):
        val = getattr(patch, field_name)
        if val is not None:
            merged[field_name] = val

    body = validate_policy_body(merged)
    new_hash = canonical_hash(_hashable_policy_body(body))
    new_seq = current.version_seq + 1
    event_id = f"prop-{new_seq}-{new_hash[:8]}"

    with open_wal_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE policy_editions SET status = 'SUPERSEDED' WHERE edition_id = ?",
            (current.edition_id,),
        )
        conn.execute(
            """
            INSERT INTO policy_editions
                (edition_id, config_hash, version_seq, status, payload_json, created_at)
            VALUES (?, ?, ?, 'ACTIVE', ?, ?)
            """,
            (patch.edition_id, new_hash, new_seq, json.dumps(body, sort_keys=True), int(patch.timestamp)),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO active_policy_pointer
                (slot_key, edition_id, config_hash, version_seq, updated_at)
            VALUES ('primary', ?, ?, ?, ?)
            """,
            (patch.edition_id, new_hash, new_seq, int(patch.timestamp)),
        )
        conn.execute(
            """
            INSERT INTO policy_propagation_log
                (event_id, from_edition, to_edition, to_hash, invalidated_modules_json, reason, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                current.edition_id,
                patch.edition_id,
                new_hash,
                json.dumps(list(DOWNSTREAM_CACHE_MODULES)),
                patch.reason,
                int(patch.timestamp),
            ),
        )
        row = conn.execute(
            "SELECT * FROM policy_editions WHERE edition_id = ?", (patch.edition_id,)
        ).fetchone()
        conn.execute("COMMIT")
        assert row is not None
        active = _row_to_edition(row)

    return PolicyActivationReceipt(
        event_id=event_id,
        previous_edition_id=current.edition_id,
        previous_hash=current.config_hash,
        active_edition=active,
        invalidated_modules=DOWNSTREAM_CACHE_MODULES,
        reason=patch.reason,
    )


def rollback_policy_edition(
    db_path: str | Path | None,
    target_edition_id: str,
    timestamp: int = 1733400600,
) -> PolicyActivationReceipt:
    """Roll back active policy pointer to a prior stored edition and emit cache invalidation."""
    current = read_active_policy(db_path)
    with open_wal_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        target_row = conn.execute(
            "SELECT * FROM policy_editions WHERE edition_id = ?", (target_edition_id,)
        ).fetchone()
        if target_row is None:
            conn.execute("ROLLBACK")
            raise ValidationError("EDITION_NOT_FOUND", f"Unknown edition_id: {target_edition_id}")

        next_seq = current.version_seq + 1
        conn.execute("UPDATE policy_editions SET status = 'ROLLED_BACK' WHERE edition_id = ?", (current.edition_id,))
        conn.execute(
            "UPDATE policy_editions SET status = 'ACTIVE', version_seq = ? WHERE edition_id = ?",
            (next_seq, target_edition_id),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO active_policy_pointer
                (slot_key, edition_id, config_hash, version_seq, updated_at)
            VALUES ('primary', ?, ?, ?, ?)
            """,
            (target_edition_id, target_row["config_hash"], next_seq, int(timestamp)),
        )
        event_id = f"rollback-{next_seq}-{target_row['config_hash'][:8]}"
        conn.execute(
            """
            INSERT INTO policy_propagation_log
                (event_id, from_edition, to_edition, to_hash, invalidated_modules_json, reason, created_at)
            VALUES (?, ?, ?, ?, ?, 'rollback', ?)
            """,
            (
                event_id,
                current.edition_id,
                target_edition_id,
                target_row["config_hash"],
                json.dumps(list(DOWNSTREAM_CACHE_MODULES)),
                int(timestamp),
            ),
        )
        updated_row = conn.execute(
            "SELECT * FROM policy_editions WHERE edition_id = ?", (target_edition_id,)
        ).fetchone()
        conn.execute("COMMIT")
        assert updated_row is not None
        active = _row_to_edition(updated_row)

    return PolicyActivationReceipt(
        event_id=event_id,
        previous_edition_id=current.edition_id,
        previous_hash=current.config_hash,
        active_edition=active,
        invalidated_modules=DOWNSTREAM_CACHE_MODULES,
        reason="rollback",
    )


def list_policy_history(db_path: str | Path | None) -> list[PolicyEdition]:
    """List all stored policy editions ordered by version_seq descending."""
    with open_wal_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM policy_editions ORDER BY version_seq DESC, created_at DESC"
        ).fetchall()
    return [_row_to_edition(r) for r in rows]
