"""SQLite WAL connection pool, atomic JSON persistence, and writable path fallback."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, Iterator


class ReasonCode(str, Enum):
    OK = "OK"
    OOD_REJECTED = "OOD_REJECTED"
    OUTSIDE_WINDOW = "OUTSIDE_WINDOW"
    MAINTENANCE_LOCK = "MAINTENANCE_LOCK"
    NO_GM_HOLD = "NO_GM_HOLD"
    VIP_LOCKOUT = "VIP_LOCKOUT"
    NEEDS_ONE_BOOST = "NEEDS_ONE_BOOST"
    EARLY_BIRD_BONUS = "EARLY_BIRD_BONUS"
    REPEAT_FATIGUE_SUPPRESSED = "REPEAT_FATIGUE_SUPPRESSED"
    EMPTY_CANDIDATES = "EMPTY_CANDIDATES"
    ZERO_RELEVANCE_SET = "ZERO_RELEVANCE_SET"
    STALE_POLICY_REJECTED = "STALE_POLICY_REJECTED"
    CACHE_INVALIDATED = "CACHE_INVALIDATED"
    # Final-board (终榜) orchestration codes
    GM_SLOT_CONFLICT = "GM_SLOT_CONFLICT"
    URGENT_ARRANGED = "URGENT_ARRANGED"
    GM_WITHDRAWN = "GM_WITHDRAWN"
    STALE_SCHEDULE_REJECTED = "STALE_SCHEDULE_REJECTED"
    SUBSTITUTE_FILL = "SUBSTITUTE_FILL"
    BRANCH_QUOTA_EXHAUSTED = "BRANCH_QUOTA_EXHAUSTED"
    NO_SUITABLE_SUBSTITUTE = "NO_SUITABLE_SUBSTITUTE"
    BATCH_DUPLICATE_SKIPPED = "BATCH_DUPLICATE_SKIPPED"
    FINAL_BOARD_PUBLISHED = "FINAL_BOARD_PUBLISHED"


class EscapeRankError(Exception):
    """Base error for escape room ranking domain failures."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ValidationError(EscapeRankError):
    """Raised when input candidate or policy payloads violate schema invariants."""


class StalePolicyError(EscapeRankError):
    """Raised on optimistic version mismatch or stale policy edition."""


def canonical_hash(payload: Any) -> str:
    """Return deterministic SHA-256 hex digest (16 chars) over canonical JSON."""
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _is_dir_writable(target_dir: Path) -> bool:
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        probe_fd, probe_name = tempfile.mkstemp(prefix=".probe_", dir=str(target_dir))
        os.close(probe_fd)
        os.unlink(probe_name)
        return True
    except OSError:
        return False


def resolve_writable_db_path(requested_path: str | Path | None) -> tuple[Path, bool]:
    """Resolve a writable SQLite path, falling back to system temp dir on read-only mounts."""
    if requested_path is None or str(requested_path).strip() == "":
        requested = Path(tempfile.gettempdir()) / "escape_room_rank" / "state.sqlite3"
    else:
        requested = Path(requested_path)

    if str(requested) == ":memory:":
        return requested, False

    if _is_dir_writable(requested.parent):
        return requested, False

    digest = canonical_hash(str(requested))[:8]
    fallback = Path(tempfile.gettempdir()) / "escape_room_rank" / f"{digest}_{requested.name}"
    fallback.parent.mkdir(parents=True, exist_ok=True)
    return fallback, True


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS policy_editions (
            edition_id TEXT PRIMARY KEY,
            config_hash TEXT NOT NULL,
            version_seq INTEGER NOT NULL,
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS active_policy_pointer (
            slot_key TEXT PRIMARY KEY,
            edition_id TEXT NOT NULL,
            config_hash TEXT NOT NULL,
            version_seq INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS rerank_traces (
            trace_id TEXT PRIMARY KEY,
            request_id TEXT NOT NULL,
            edition_id TEXT NOT NULL,
            config_hash TEXT NOT NULL,
            player_id TEXT NOT NULL,
            candidate_count INTEGER NOT NULL,
            selected_count INTEGER NOT NULL,
            ndcg_at_k REAL NOT NULL,
            ild_score REAL NOT NULL,
            invalidated_caches_json TEXT NOT NULL,
            trace_json TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS policy_propagation_log (
            event_id TEXT PRIMARY KEY,
            from_edition TEXT NOT NULL,
            to_edition TEXT NOT NULL,
            to_hash TEXT NOT NULL,
            invalidated_modules_json TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        """
    )


@contextmanager
def open_wal_connection(db_path: str | Path | None) -> Iterator[sqlite3.Connection]:
    """Open SQLite connection configured with WAL journaling and guaranteed schema."""
    resolved, _ = resolve_writable_db_path(db_path)
    target = ":memory:" if str(resolved) == ":memory:" else str(resolved)
    conn = sqlite3.connect(target, timeout=10.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        if target != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        _ensure_schema(conn)
        yield conn
    finally:
        conn.close()


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    """Write JSON atomically via temp file + fsync + os.replace with temp-dir fallback."""
    dest = Path(target_path)
    if not _is_dir_writable(dest.parent):
        dest = Path(tempfile.gettempdir()) / "escape_room_rank" / dest.name
        dest.parent.mkdir(parents=True, exist_ok=True)

    serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return dest
