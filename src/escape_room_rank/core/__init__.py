"""Core SQLite WAL, atomic JSON, canonical hashing, and error primitives."""

from .room_sqlite import (
    EscapeRankError,
    ReasonCode,
    StalePolicyError,
    ValidationError,
    atomic_write_json,
    canonical_hash,
    open_wal_connection,
    resolve_writable_db_path,
)

__all__ = [
    "EscapeRankError",
    "ReasonCode",
    "StalePolicyError",
    "ValidationError",
    "atomic_write_json",
    "canonical_hash",
    "open_wal_connection",
    "resolve_writable_db_path",
]
