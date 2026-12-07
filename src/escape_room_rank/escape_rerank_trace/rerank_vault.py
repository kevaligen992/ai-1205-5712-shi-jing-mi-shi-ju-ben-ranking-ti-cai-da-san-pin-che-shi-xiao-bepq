"""SQLite WAL rerank trace persistence, idempotent deduplication, and ablation analytics."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from escape_room_rank.core import atomic_write_json, canonical_hash, open_wal_connection

from .contracts import AblationDelta, RerankTraceEntry, TraceQuerySummary


def build_trace_id(request_id: str, edition_id: str, config_hash: str) -> str:
    """Derive deterministic trace ID for idempotent rerank trace persistence."""
    digest = canonical_hash({"request_id": request_id, "edition_id": edition_id, "config_hash": config_hash})
    return f"trc-{digest}"


def persist_trace_entry(db_path: str | Path | None, entry: RerankTraceEntry) -> RerankTraceEntry:
    """Insert or replace rerank audit trace entry in SQLite WAL."""
    payload = entry.to_dict()
    with open_wal_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT OR REPLACE INTO rerank_traces (
                trace_id, request_id, edition_id, config_hash, player_id,
                candidate_count, selected_count, ndcg_at_k, ild_score,
                invalidated_caches_json, trace_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.trace_id,
                entry.request_id,
                entry.edition_id,
                entry.config_hash,
                entry.player_id,
                entry.candidate_count,
                entry.selected_count,
                float(entry.ndcg_at_k),
                float(entry.ild_score),
                json.dumps(list(entry.invalidated_caches)),
                json.dumps(payload, sort_keys=True, ensure_ascii=False),
                int(entry.created_at),
            ),
        )
        conn.execute("COMMIT")
    return entry


def _decode_trace_row(raw_json: str) -> RerankTraceEntry:
    data = json.loads(raw_json)
    abl_raw = data.get("ablation")
    ablation = None
    if isinstance(abl_raw, dict):
        ablation = AblationDelta(
            raw_ndcg_at_k=float(abl_raw.get("raw_ndcg_at_k", 0.0)),
            reranked_ndcg_at_k=float(abl_raw.get("reranked_ndcg_at_k", 0.0)),
            raw_ild=float(abl_raw.get("raw_ild", 0.0)),
            reranked_ild=float(abl_raw.get("reranked_ild", 0.0)),
            carpool_urgent_promoted=int(abl_raw.get("carpool_urgent_promoted", 0)),
            ood_rejected_count=int(abl_raw.get("ood_rejected_count", 0)),
            fatigue_suppressed_count=int(abl_raw.get("fatigue_suppressed_count", 0)),
        )
    return RerankTraceEntry(
        trace_id=str(data["trace_id"]),
        request_id=str(data["request_id"]),
        edition_id=str(data["edition_id"]),
        config_hash=str(data["config_hash"]),
        player_id=str(data["player_id"]),
        candidate_count=int(data["candidate_count"]),
        selected_count=int(data["selected_count"]),
        ndcg_at_k=float(data["ndcg_at_k"]),
        ild_score=float(data["ild_score"]),
        invalidated_caches=tuple(data.get("invalidated_caches") or ()),
        ranked_session_ids=tuple(data.get("ranked_session_ids") or ()),
        reason_histogram={str(k): int(v) for k, v in (data.get("reason_histogram") or {}).items()},
        ablation=ablation,
        created_at=int(data.get("created_at", 0)),
    )


def query_trace_summary(
    db_path: str | Path | None,
    edition_id: str | None = None,
    limit: int = 25,
) -> TraceQuerySummary:
    """Query recent rerank traces and compute aggregated metrics."""
    with open_wal_connection(db_path) as conn:
        if edition_id:
            rows = conn.execute(
                "SELECT trace_json FROM rerank_traces WHERE edition_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (edition_id, int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT trace_json FROM rerank_traces ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (int(limit),),
            ).fetchall()

    entries = tuple(_decode_trace_row(r["trace_json"]) for r in rows)
    if not entries:
        return TraceQuerySummary(
            total_traces=0,
            mean_ndcg=0.0,
            mean_ild=0.0,
            total_ood_rejected=0,
            total_cache_invalidations=0,
            entries=(),
        )

    n = len(entries)
    mean_ndcg = sum(e.ndcg_at_k for e in entries) / n
    mean_ild = sum(e.ild_score for e in entries) / n
    ood_total = sum(e.ablation.ood_rejected_count if e.ablation else 0 for e in entries)
    inv_total = sum(len(e.invalidated_caches) for e in entries)
    return TraceQuerySummary(
        total_traces=n,
        mean_ndcg=mean_ndcg,
        mean_ild=mean_ild,
        total_ood_rejected=ood_total,
        total_cache_invalidations=inv_total,
        entries=entries,
    )


def fetch_trace_by_id(db_path: str | Path | None, trace_id: str) -> RerankTraceEntry | None:
    """Fetch a single trace entry by its deterministic trace_id."""
    with open_wal_connection(db_path) as conn:
        row = conn.execute(
            "SELECT trace_json FROM rerank_traces WHERE trace_id = ?",
            (trace_id,),
        ).fetchone()
    if row is None:
        return None
    return _decode_trace_row(row["trace_json"])


def export_traces_snapshot(
    db_path: str | Path | None,
    output_path: str | Path,
    limit: int = 50,
) -> dict[str, Any]:
    """Export recent traces atomically to a JSON artifact file."""
    summary = query_trace_summary(db_path, limit=limit)
    payload = summary.to_dict()
    written = atomic_write_json(output_path, payload)
    return {"written_path": str(written), "total_traces": summary.total_traces}
