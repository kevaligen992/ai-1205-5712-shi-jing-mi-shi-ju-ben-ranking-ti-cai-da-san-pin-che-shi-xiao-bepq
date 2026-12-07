"""Public facade service for recording and inspecting escape rerank traces."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .contracts import AblationDelta, RerankTraceEntry, TraceQuerySummary
from .rerank_vault import (
    build_trace_id,
    export_traces_snapshot,
    fetch_trace_by_id,
    persist_trace_entry,
    query_trace_summary,
)


class EscapeRerankTraceService:
    """Stores rerank execution traces, counterfactual ablation deltas, and policy stamps."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self._db_path = db_path

    def record_trace(
        self,
        *,
        request_id: str,
        edition_id: str,
        config_hash: str,
        player_id: str,
        candidate_count: int,
        selected_count: int,
        ndcg_at_k: float,
        ild_score: float,
        invalidated_caches: tuple[str, ...],
        ranked_session_ids: tuple[str, ...],
        reason_histogram: dict[str, int],
        ablation: AblationDelta | None = None,
        created_at: int = 1733400000,
    ) -> RerankTraceEntry:
        trace_id = build_trace_id(request_id, edition_id, config_hash)
        entry = RerankTraceEntry(
            trace_id=trace_id,
            request_id=request_id,
            edition_id=edition_id,
            config_hash=config_hash,
            player_id=player_id,
            candidate_count=candidate_count,
            selected_count=selected_count,
            ndcg_at_k=ndcg_at_k,
            ild_score=ild_score,
            invalidated_caches=tuple(invalidated_caches),
            ranked_session_ids=tuple(ranked_session_ids),
            reason_histogram=dict(reason_histogram),
            ablation=ablation,
            created_at=int(created_at),
        )
        return persist_trace_entry(self._db_path, entry)

    def get_trace(self, trace_id: str) -> RerankTraceEntry | None:
        return fetch_trace_by_id(self._db_path, trace_id)

    def summarize(self, edition_id: str | None = None, limit: int = 25) -> TraceQuerySummary:
        return query_trace_summary(self._db_path, edition_id=edition_id, limit=limit)

    def export_snapshot(self, output_path: str | Path, limit: int = 50) -> dict[str, Any]:
        return export_traces_snapshot(self._db_path, output_path=output_path, limit=limit)
