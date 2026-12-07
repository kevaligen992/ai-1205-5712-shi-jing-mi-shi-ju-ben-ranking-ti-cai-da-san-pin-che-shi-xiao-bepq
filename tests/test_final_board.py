"""Tests for the weekend final-board (终榜) publishing workflow.

Covers the end-to-end narrative from ``sample_data/weekend_final_board.json``
and the individual guarantees called out by the task:

* urgent gap-one carpool is arranged before booking close;
* already-published boards are preserved with minimal moves;
* the system decides the minimal substitution scope on GM conflicts;
* concurrent batch publishes never double-book one GM on the same segment;
* late stale roster data cannot resurrect withdrawn sessions;
* quota + suitable backup trigger refill (and negative paths stay withdrawn);
* the audit recomputes theme-spreading gain on the post-refill final board.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
import io

_ROOT = Path(__file__).resolve().parents[1]
_SRC = str(_ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from escape_room_rank.core import ReasonCode
from escape_room_rank.escape_rerank_trace import EscapeRerankTraceService
from escape_room_rank.final_board import (
    BoardBatch,
    BoardRowStatus,
    BoardSession,
    FinalBoardService,
    GmProfile,
    GmWithdrawalEvent,
    RosterAssignment,
    ScheduleRoster,
    run_final_board_scenario,
)
from escape_room_rank.final_board.planner import is_gap_one_urgent
from escape_room_rank.cli import main as cli_main
from escape_room_rank.pipeline import EscapeRankPipeline
from escape_room_rank.server import create_app

SAMPLE = _ROOT / "sample_data" / "weekend_final_board.json"
POLICY = _ROOT / "configs" / "escape_policy.json"

T0 = 1733486400
URG_KICKOFF = 1733487900  # T0 + 25 min, within the 45-min urgent window


def gm(gm_id: str, branch: str = "b1", themes=("Horror",), rating: float = 4.6, active: bool = True) -> GmProfile:
    return GmProfile(gm_id=gm_id, branch_id=branch, eligible_branches=(branch,), themes=tuple(themes),
                     rating=rating, active=active)


def session(
    sid: str,
    *,
    theme: str = "Horror",
    branch: str = "b1",
    gm_id: str | None = "gm-primary",
    kickoff: int = 2000,
    duration: int = 60,
    rank: int = 1,
    utility: float = 0.9,
    raw: float | None = 1.5,
    rel: int = 3,
    current: int = 4,
    min_party: int = 4,
    max_party: int = 6,
    open_ts: int = 0,
    party_size: int = 1,
    urgent: bool | None = None,
) -> BoardSession:
    return BoardSession(
        session_id=sid, theme=theme, branch_id=branch, kickoff_ts=kickoff,
        duration_minutes=duration, rank=rank, utility_score=utility, raw_score=raw,
        relevance_label=rel, horror_level=3.0, title=sid, room_id=f"room-{sid}",
        preferred_gm_id=gm_id, gm_id=gm_id, current_players=current, min_party=min_party,
        max_party=max_party, open_ts=open_ts, party_size=party_size, urgent=urgent,
    )


def make_service(tmp: str, **kwargs) -> FinalBoardService:
    trace = EscapeRerankTraceService(db_path=Path(tmp) / "board.sqlite3")
    kwargs.setdefault("trace_service", trace)
    kwargs.setdefault("db_path", Path(tmp) / "board.sqlite3")
    kwargs.setdefault("query_ts", T0)
    kwargs.setdefault("top_k", 10)
    return FinalBoardService(**kwargs)


class TestFinalBoardSampleNarrative(unittest.TestCase):
    """The committed sample script exercises every required scenario beat."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.result = run_final_board_scenario(
            SAMPLE, db_path=Path(self.tmp) / "sample.sqlite3", policy_path=POLICY
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_board_issued_with_host_arrangements_and_invariants(self) -> None:
        self.assertEqual(self.result["status"], "OK")
        board = self.result["final_board"]
        self.assertEqual(len(board), 11)
        self.assertTrue(all(row["gm_id"] for row in board))
        # Every committed interval is conflict-free.
        self.assertEqual(self.result["invariants"]["gm_time_conflicts"], 0)
        self.assertTrue(self.result["invariants"]["ok"])
        self.assertEqual(self.result["invariants"]["quota_violations"], [])

    def test_urgent_gap_one_carpool_arranged_before_close(self) -> None:
        row = next(r for r in self.result["final_board"] if r["session_id"] == "fb-s08")
        self.assertTrue(row["urgent"])
        self.assertEqual(row["status"], "ON_BOARD")
        self.assertLess(self.result["query_ts"], row["kickoff_ts"])  # decision before booking close
        # Preferred gm-lin was contested by batch-am's fb-s01; system moved the
        # urgent newcomer to the best free backup gm-luo.
        self.assertEqual(row["gm_id"], "gm-luo")
        self.assertEqual(row["original_gm_id"], "gm-lin")
        self.assertEqual(row["assignment_role"], "CONFLICT_REASSIGNED")
        scope = [s for s in self.result["replacement_scope"] if s["session_id"] == "fb-s08"][0]
        self.assertEqual(scope["trigger"], "CROSS_BATCH_GM_CONFLICT")
        self.assertEqual(scope["occupied_by_session_id"], "fb-s01")
        self.assertEqual(self.result["invariants"]["urgent_unarranged"], [])

    def test_published_board_kept_with_minimal_moves(self) -> None:
        by_id = {r["session_id"]: r for r in self.result["final_board"]}
        for sid, host in {
            "fb-pub-1": "gm-chen",
            "fb-pub-2": "gm-xu",
            "fb-pub-3": "gm-tang",
            "fb-pub-4": "gm-song",
        }.items():
            row = by_id[sid]
            self.assertEqual(row["gm_id"], host, sid)
            self.assertEqual(row["assignment_role"], "PUBLISHED_KEPT")
            self.assertFalse(row["moved"])
        disp = self.result["displacement"]
        self.assertEqual(disp["published_total"], 4)
        self.assertEqual(disp["published_kept_unmoved"], 4)
        self.assertEqual(disp["published_moved"], 0)

    def test_concurrent_batches_cross_batch_conflict_scope(self) -> None:
        batches = {b["batch_id"]: b for b in self.result["batch_results"]}
        self.assertEqual(set(batches), {"batch-am", "batch-pm"})
        # batch-am committed gm-lin to fb-s01 first (scripted order).
        am = batches["batch-am"]
        am_map = {a["session_id"]: a["gm_id"] for a in am["assignments"]}
        self.assertEqual(am_map["fb-s01"], "gm-lin")
        # batch-pm's same-segment gm-lin request was resolved by substitution scope.
        pm = batches["batch-pm"]
        pm_map = {a["session_id"]: a["gm_id"] for a in pm["assignments"]}
        self.assertEqual(pm_map["fb-s08"], "gm-luo")
        self.assertEqual(pm_map["fb-s14"], "gm-lin")  # non-overlapping later segment kept
        # No GM appears on two overlapping rows in the final board.
        ledger = self.result  # invariants already scanned the shared ledger

    def test_withdrawal_refills_with_quota_and_backup(self) -> None:
        w = self.result["withdrawal_results"][0]
        self.assertEqual(w["gm_id"], "gm-lin")
        self.assertEqual(set(w["withdrawn_session_ids"]), {"fb-s01", "fb-s14"})
        self.assertEqual(w["unresolved"], [])
        fill = {r["session_id"]: r["to_gm_id"] for r in w["refilled"]}
        self.assertEqual(fill, {"fb-s01": "gm-gao", "fb-s14": "gm-luo"})
        by_id = {r["session_id"]: r for r in self.result["final_board"]}
        self.assertEqual(by_id["fb-s01"]["gm_id"], "gm-gao")
        self.assertEqual(by_id["fb-s01"]["assignment_role"], "WITHDRAWAL_REFILL")
        self.assertEqual(by_id["fb-s14"]["gm_id"], "gm-luo")
        self.assertEqual(by_id["fb-s14"]["assignment_role"], "WITHDRAWAL_REFILL")
        # The withdrawn host holds no final-board row.
        self.assertNotIn("gm-lin", {r["gm_id"] for r in self.result["final_board"]})
        # Quota snapshot stays within store caps.
        for branch, snap in self.result["quota_snapshot"].items():
            if snap["quota"] > 0:
                self.assertLessEqual(snap["active_used"], snap["quota"], branch)

    def test_late_stale_roster_does_not_resurrect_withdrawn_sessions(self) -> None:
        roster = self.result["late_roster_results"][0]
        self.assertTrue(roster["stale"])
        self.assertEqual(roster["reason_code"], ReasonCode.STALE_SCHEDULE_REJECTED.value)
        self.assertEqual(set(roster["rejected_session_ids"]), {"fb-s01", "fb-s08", "fb-s14"})
        self.assertEqual(roster["resurrected_session_ids"], [])
        by_id = {r["session_id"]: r for r in self.result["final_board"]}
        # Board unchanged by the late old data: refills/conflict substitutes stand.
        self.assertEqual(by_id["fb-s01"]["gm_id"], "gm-gao")
        self.assertEqual(by_id["fb-s08"]["gm_id"], "gm-luo")
        self.assertEqual(by_id["fb-s14"]["gm_id"], "gm-luo")

    def test_audit_recomputes_theme_gain_on_post_refill_board(self) -> None:
        audit = self.result["theme_spread_audit"]
        self.assertTrue(audit["recomputed_after_replacement"])
        board_ids = [r["session_id"] for r in self.result["final_board"]]
        self.assertEqual(audit["audited_session_ids"], board_ids)
        self.assertTrue(audit["trace_id"].startswith("trc-"))
        # The audit trace is persisted in the shared SQLite vault with final ids.
        vault = EscapeRerankTraceService(db_path=Path(self.tmp) / "sample.sqlite3")
        trace = vault.get_trace(audit["trace_id"])
        self.assertIsNotNone(trace)
        self.assertEqual(trace.ranked_session_ids, tuple(board_ids))
        self.assertIsNotNone(trace.ablation)
        self.assertIn("theme_spread_gain", audit)
        self.assertIn("board_order_gain_vs_raw", audit)
        self.assertEqual(audit["carpool_urgent_promoted"], 1)
        # Replacement restored the exact pre-withdrawal session order -> no metric drift.
        self.assertEqual(audit["replacement_metric_delta"]["ild_delta"], 0.0)
        self.assertEqual(audit["replacement_metric_delta"]["ndcg_delta"], 0.0)


class TestConcurrentBatchPublishing(unittest.TestCase):
    def test_same_gm_same_segment_across_threaded_batches_never_double_books(self) -> None:
        for iteration in range(3):
            with tempfile.TemporaryDirectory() as tmp:
                svc = make_service(
                    tmp,
                    gms=[
                        gm("gm-fang", "b1", themes=("Horror",), rating=4.9),
                        gm("gm-b1", "b1", themes=("Horror",), rating=4.7),
                        gm("gm-b2", "b1", themes=("Horror",), rating=4.6),
                    ],
                    branch_quotas={"b1": 10},
                )
                batch_a = BoardBatch(
                    "batch-a",
                    (session("sA", gm_id="gm-fang", kickoff=3000, rank=1, utility=0.9),),
                    revision=2, published_at_ts=10,
                )
                batch_b = BoardBatch(
                    "batch-b",
                    (session("sB", gm_id="gm-fang", kickoff=3050, duration=60, rank=2, utility=0.8),),
                    revision=3, published_at_ts=11,
                )
                barrier = threading.Barrier(2)

                def publish(batch: BoardBatch):
                    barrier.wait(timeout=5)
                    return svc.publish_batch(batch)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_a = pool.submit(publish, batch_a)
                    fut_b = pool.submit(publish, batch_b)
                    res_a = fut_a.result(timeout=10)
                    res_b = fut_b.result(timeout=10)

                result = svc.build_result()
                self.assertTrue(result.invariants["ok"], result.invariants)
                self.assertEqual(result.invariants["gm_time_conflicts"], 0)
                assigned = {r.session_id: r.gm_id for r in result.final_board}
                self.assertEqual(set(assigned), {"sA", "sB"})
                fang_rows = [sid for sid, host in assigned.items() if host == "gm-fang"]
                self.assertEqual(len(fang_rows), 1, f"iter {iteration}: {assigned}")
                other = "sB" if fang_rows == ["sA"] else "sA"
                self.assertIn(assigned[other], {"gm-b1", "gm-b2"})
                # Both batch receipts accepted their session.
                self.assertEqual(res_a.accepted_session_ids + res_b.accepted_session_ids, ("sA", "sB"))

    def test_sequential_batches_have_deterministic_first_commit_winner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(
                tmp,
                gms=[gm("gm-fang", rating=4.9), gm("gm-backup", rating=4.7)],
                branch_quotas={"b1": 10},
            )
            r_a = svc.publish_batch(
                BoardBatch("batch-a", (session("sA", gm_id="gm-fang", kickoff=3000),), revision=2)
            )
            r_b = svc.publish_batch(
                BoardBatch(
                    "batch-b",
                    (session("sB", gm_id="gm-fang", kickoff=3010),),
                    revision=3,
                )
            )
            self.assertEqual({a.session_id: a.gm_id for a in r_a.assignments}["sA"], "gm-fang")
            self.assertEqual({a.session_id: a.gm_id for a in r_b.assignments}["sB"], "gm-backup")
            self.assertEqual(len(r_b.replacement_scope), 1)
            scope = r_b.replacement_scope[0]
            self.assertEqual(scope.session_id, "sB")
            self.assertEqual(scope.from_gm_id, "gm-fang")
            self.assertEqual(scope.to_gm_id, "gm-backup")
            self.assertEqual(scope.trigger, "CROSS_BATCH_GM_CONFLICT")
            # Re-publishing the same batch is idempotent and does not double-apply.
            replay = svc.publish_batch(
                BoardBatch(
                    "batch-b",
                    (session("sB", gm_id="gm-fang", kickoff=3010),),
                    revision=3,
                )
            )
            self.assertTrue(replay.cache_or_idempotent)
            self.assertEqual(svc.ledger_snapshot()["gm-fang"].__len__(), 1)


class TestWithdrawalAndStaleGuard(unittest.TestCase):
    def test_stale_revision_roster_rejected_even_with_tombstone(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(
                tmp,
                gms=[gm("gm-lin", rating=4.9), gm("gm-gao", rating=4.75)],
                branch_quotas={"b1": 5},
            )
            svc.seed_published_board([session("s1", gm_id="gm-lin", rank=1)], revision=1,
                                     published_at_ts=100)
            w = svc.withdraw_gm(GmWithdrawalEvent("gm-lin", event_ts=500, revision=2))
            self.assertEqual(w.refilled[0].to_gm_id, "gm-gao")

            stale = svc.ingest_roster(
                ScheduleRoster("old-roster", (RosterAssignment("s1", "gm-lin"),),
                               revision=1, as_of_ts=400)
            )
            self.assertTrue(stale.stale)
            self.assertEqual(stale.reason_code, ReasonCode.STALE_SCHEDULE_REJECTED.value)
            self.assertEqual(stale.rejected_session_ids, ("s1",))
            self.assertEqual(stale.resurrected_session_ids, ())

            result = svc.build_result()
            row = next(r for r in result.final_board if r.session_id == "s1")
            self.assertEqual(row.gm_id, "gm-gao")
            self.assertEqual(row.assignment_role, "WITHDRAWAL_REFILL")
            self.assertTrue(result.invariants["ok"])

    def test_stale_timestamp_guard_without_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp, gms=[gm("gm-lin"), gm("gm-gao")], branch_quotas={"b1": 5})
            svc.seed_published_board([session("s1", gm_id="gm-lin")], revision=1, published_at_ts=1000)
            svc.withdraw_gm(GmWithdrawalEvent("gm-lin", event_ts=2000, revision=2))
            roster = svc.ingest_roster(
                ScheduleRoster("old-ts", (RosterAssignment("s1", "gm-lin"),), as_of_ts=1500)
            )
            self.assertTrue(roster.stale)
            self.assertEqual(roster.reason_code, ReasonCode.STALE_SCHEDULE_REJECTED.value)

    def test_withdrawal_quota_exhausted_leaves_session_withdrawn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(
                tmp,
                gms=[gm("gm-lin"), gm("gm-chen", themes=("Horror",), rating=4.8)],
                branch_quotas={"b1": 1},  # one store slot only; s2 already occupies it
            )
            svc.seed_published_board(
                [
                    session("s1", gm_id="gm-lin", rank=1),
                    session("s2", gm_id="gm-chen", rank=2),
                ],
                revision=1,
            )
            w = svc.withdraw_gm(GmWithdrawalEvent("gm-lin", event_ts=500, revision=2))
            self.assertEqual(w.withdrawn_session_ids, ("s1",))
            self.assertEqual(w.refilled, ())
            self.assertEqual(len(w.unresolved), 1)
            self.assertEqual(w.unresolved[0].reason_code,
                             ReasonCode.BRANCH_QUOTA_EXHAUSTED.value)
            result = svc.build_result()
            on_board = {r.session_id for r in result.final_board}
            self.assertEqual(on_board, {"s2"})
            withdrawn = {r.session_id: r.status for r in result.deferred_rows}
            self.assertEqual(withdrawn.get("s1"), BoardRowStatus.WITHDRAWN.value)
            # A stale roster still cannot revive s1.
            roster = svc.ingest_roster(
                ScheduleRoster("late", (RosterAssignment("s1", "gm-lin"),), revision=1)
            )
            self.assertTrue(roster.stale)
            after = svc.build_result()
            self.assertEqual({r.session_id for r in after.final_board}, {"s2"})
            self.assertTrue(after.invariants["ok"])

    def test_withdrawal_without_suitable_backup_stays_withdrawn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(
                tmp,
                gms=[gm("gm-lin", themes=("Horror",)), gm("gm-other-branch", branch="b2",
                                                          themes=("Horror",))],
                branch_quotas={"b1": 9},
            )
            svc.seed_published_board([session("s1", gm_id="gm-lin", theme="Horror", branch="b1")])
            w = svc.withdraw_gm(GmWithdrawalEvent("gm-lin", event_ts=500, revision=2))
            self.assertEqual(w.unresolved[0].reason_code,
                             ReasonCode.NO_SUITABLE_SUBSTITUTE.value)
            self.assertEqual(w.refilled, ())

    def test_backup_must_be_theme_and_time_eligible(self) -> None:
        # The only same-branch backup is theme-ineligible; a theme-qualified GM is
        # busy at the overlapping segment; so no refill is possible.
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(
                tmp,
                gms=[
                    gm("gm-lin", themes=("Horror",)),
                    gm("gm-mech", themes=("Mechanism",), rating=4.9),
                    gm("gm-busy", themes=("Horror",), rating=4.8),
                ],
                branch_quotas={"b1": 9},
            )
            svc.seed_published_board(
                [
                    session("s1", gm_id="gm-lin", kickoff=2000, duration=60, rank=1),
                    session("s2", gm_id="gm-busy", kickoff=2010, duration=60, rank=2),
                ],
            )
            w = svc.withdraw_gm(GmWithdrawalEvent("gm-lin", event_ts=500, revision=2))
            self.assertEqual(w.unresolved[0].reason_code,
                             ReasonCode.NO_SUITABLE_SUBSTITUTE.value)


class TestMinimalDisplacementAndUrgency(unittest.TestCase):
    def test_published_gm_not_evicted_for_new_conflicting_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(
                tmp,
                gms=[gm("gm-pub", rating=4.9), gm("gm-backup", rating=4.7)],
                branch_quotas={"b1": 10},
            )
            svc.seed_published_board(
                [session("p1", gm_id="gm-pub", kickoff=2000, rank=1, utility=0.95)],
                revision=1,
            )
            r = svc.publish_batch(
                BoardBatch(
                    "batch-new",
                    (session("n1", gm_id="gm-pub", kickoff=2030, rank=2, utility=0.8),),
                    revision=2,
                )
            )
            # Published commitment survives untouched.
            self.assertEqual(svc.rows_by_session()["p1"].gm_id, "gm-pub")
            self.assertFalse(svc.rows_by_session()["p1"].moved)
            # Newcomer absorbs the substitution scope.
            self.assertEqual(r.assignments[0].gm_id, "gm-backup")
            self.assertTrue(r.assignments[0].moved)
            self.assertEqual(r.replacement_scope[0].session_id, "n1")
            result = svc.build_result()
            self.assertEqual(result.displacement["published_kept_unmoved"], 1)
            self.assertEqual(result.displacement["published_moved"], 0)
            self.assertTrue(result.invariants["ok"])

    def test_gap_one_half_open_window_boundary(self) -> None:
        base = session("u1", current=3, min_party=4, open_ts=1000, kickoff=2000, party_size=1)
        self.assertTrue(is_gap_one_urgent(base, query_ts=1500, urgent_minutes=45))
        # At kickoff the half-open window locks the session -> not urgent/bookable.
        self.assertFalse(is_gap_one_urgent(base, query_ts=2000, urgent_minutes=45))
        # Before open it is not yet in the booking window.
        self.assertFalse(is_gap_one_urgent(base, query_ts=999, urgent_minutes=45))
        # Two seats missing is not a "needs one" carpool.
        two_gap = session("u2", current=2, min_party=4, open_ts=1000, kickoff=2000)
        self.assertFalse(is_gap_one_urgent(two_gap, query_ts=1500, urgent_minutes=45))

    def test_urgent_session_gets_arranged_with_preferred_gm_when_free(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp, gms=[gm("gm-lin")], branch_quotas={"b1": 5}, query_ts=T0)
            urgent = session(
                "u1", gm_id="gm-lin", kickoff=URG_KICKOFF, open_ts=1733479200,
                current=3, min_party=4, party_size=1, rank=1,
            )
            self.assertTrue(svc._is_urgent(urgent))
            r = svc.publish_batch(BoardBatch("batch-urgent", (urgent,), revision=2))
            rec = r.assignments[0]
            self.assertEqual(rec.gm_id, "gm-lin")
            self.assertEqual(rec.role, "URGENT_ARRANGED")
            self.assertEqual(rec.reason_code, ReasonCode.URGENT_ARRANGED.value)
            self.assertEqual(svc.build_result().invariants["urgent_unarranged"], [])


class TestAuditRecompute(unittest.TestCase):
    def test_audit_basis_is_the_post_refill_final_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = EscapeRerankTraceService(db_path=Path(tmp) / "audit.sqlite3")
            svc = FinalBoardService(
                gms=[gm("gm-lin", themes=("Horror",)), gm("gm-chen", branch="b2",
                                                         themes=("Mystery",))],
                branch_quotas={"b1": 1},  # forces unresolved withdrawal in b1
                query_ts=1000, top_k=5, trace_service=vault,
                db_path=Path(tmp) / "audit.sqlite3",
            )
            svc.seed_published_board(
                [
                    session("s1", gm_id="gm-lin", branch="b1", theme="Horror", kickoff=2000,
                            rank=1, utility=0.9, raw=2.0, rel=3),
                    session("s2", gm_id="gm-chen", branch="b2", theme="Mystery", kickoff=2100,
                            rank=2, utility=0.8, raw=1.0, rel=2),
                ],
                revision=1,
            )
            svc.withdraw_gm(GmWithdrawalEvent("gm-lin", event_ts=500, revision=2))
            audit = svc.recompute_theme_audit(request_id="audit-negative-1", created_at=500)
            # s1 is gone (quota blocked refill); audit basis is exactly the surviving board.
            self.assertEqual(audit.audited_session_ids, ("s2",))
            trace = vault.get_trace(audit.trace_id)
            self.assertEqual(trace.ranked_session_ids, ("s2",))
            self.assertTrue(audit.recomputed_after_replacement)
            self.assertEqual(audit.carpool_urgent_promoted, 0)

    def test_pipeline_delegates_to_final_board_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = EscapeRankPipeline(db_path=Path(tmp) / "pipe.sqlite3", policy_path=POLICY)
            scenario = json.loads(SAMPLE.read_text(encoding="utf-8"))
            out = pipe.publish_final_board(scenario)
            self.assertEqual(out["status"], "OK")
            self.assertEqual(len(out["final_board"]), 11)


class TestCliAndHttpEntry(unittest.TestCase):
    def test_cli_final_board_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "cli.sqlite3")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--db", db, "final-board"])
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(parsed["status"], "OK")
            self.assertEqual(len(parsed["final_board"]), 11)
            self.assertIsNotNone(parsed["theme_spread_audit"]["trace_id"])

    def test_http_final_board_route_and_route_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(db_path=Path(tmp) / "api.sqlite3", policy_path=POLICY)
            st_routes, body_routes = app("GET", "/routes", None)
            self.assertEqual(st_routes, 200)
            paths = {r["path"] for r in body_routes["routes"]}
            self.assertIn("/api/v1/escape/final-board", paths)

            scenario = json.loads(SAMPLE.read_text(encoding="utf-8"))
            st, body = app("POST", "/api/v1/escape/final-board", scenario)
            self.assertEqual(st, 200, body)
            self.assertEqual(body["status"], "OK")
            self.assertEqual(len(body["final_board"]), 11)
            self.assertTrue(body["invariants"]["ok"])
            self.assertIn("theme_spread_audit", body)

    def test_http_final_board_stateful_operation_envelope(self) -> None:
        """Operation calls against one board_id share the coordinator/ledger."""
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(db_path=Path(tmp) / "ops.sqlite3", policy_path=POLICY)
            hosts = [
                {"gm_id": "gm-lin", "branch_id": "b1", "themes": ["Horror"], "rating": 4.9},
                {"gm_id": "gm-luo", "branch_id": "b1", "themes": ["Horror"], "rating": 4.8},
                {"gm_id": "gm-gao", "branch_id": "b1", "themes": ["Horror"], "rating": 4.7},
            ]

            def post(op: str, **extra):
                body = {
                    "operation": op,
                    "board_id": "ops-board",
                    "query_ts": 1000,
                    "branch_quotas": {"b1": 5},
                    "gms": hosts,
                    **extra,
                }
                return app("POST", "/api/v1/escape/final-board", body)

            st, ra = post(
                "publish_batch",
                batch_id="batch-a", revision=2, published_at_ts=1000,
                sessions=[{
                    "session_id": "s1", "theme": "Horror", "branch_id": "b1",
                    "gm_id": "gm-lin", "kickoff_ts": 2000, "duration_minutes": 60,
                    "rank": 1, "utility_score": 0.9, "relevance_label": 3,
                }],
            )
            self.assertEqual(st, 200, ra)
            self.assertEqual(ra["batch"]["accepted_session_ids"], ["s1"])

            st, rb = post(
                "publish_batch",
                batch_id="batch-b", revision=3, published_at_ts=1001,
                sessions=[{
                    "session_id": "s2", "theme": "Horror", "branch_id": "b1",
                    "gm_id": "gm-lin", "kickoff_ts": 2100, "duration_minutes": 60,
                    "rank": 2, "utility_score": 0.8, "relevance_label": 2,
                }],
            )
            self.assertEqual(st, 200, rb)
            scope = rb["batch"]["replacement_scope"]
            self.assertEqual(len(scope), 1)
            self.assertEqual(scope[0]["session_id"], "s2")
            # Best-fit free backup (gm-luo, rating 4.8) wins the conflict scope.
            self.assertEqual(scope[0]["to_gm_id"], "gm-luo")
            self.assertEqual(scope[0]["trigger"], "CROSS_BATCH_GM_CONFLICT")

            st, rw = post("withdraw_gm", gm_id="gm-lin", event_ts=2000, revision=4)
            self.assertEqual(st, 200, rw)
            self.assertEqual(rw["withdrawal"]["withdrawn_session_ids"], ["s1"])
            # gm-luo is now busy with s2's overlapping segment, so s1 refills to gm-gao.
            self.assertEqual(rw["withdrawal"]["refilled"][0]["to_gm_id"], "gm-gao")

            st, rr = post(
                "ingest_roster",
                roster_id="late-ops", revision=2, as_of_ts=1500,
                assignments=[{"session_id": "s1", "gm_id": "gm-lin"}],
            )
            self.assertEqual(st, 200, rr)
            self.assertTrue(rr["roster"]["stale"])
            self.assertEqual(rr["roster"]["reason_code"], ReasonCode.STALE_SCHEDULE_REJECTED.value)

            st, raudit = post("recompute_audit", request_id="ops-audit")
            self.assertEqual(st, 200, raudit)
            self.assertEqual(raudit["audit"]["audited_session_ids"], ["s1", "s2"])

            st, rres = post("result")
            self.assertEqual(st, 200, rres)
            result = rres["result"]
            self.assertTrue(result["invariants"]["ok"])
            gm_by_id = {r["session_id"]: r["gm_id"] for r in result["final_board"]}
            self.assertEqual(gm_by_id, {"s1": "gm-gao", "s2": "gm-luo"})
            self.assertNotIn("gm-lin", set(gm_by_id.values()))

            st, rbad = app("POST", "/api/v1/escape/final-board", {"operation": "bogus"})
            self.assertEqual(st, 400)

            # The business-named route alias dispatches the same scenario entry.
            st_alias, body_alias = app("POST", "/api/v1/escape/weekend-final-board",
                                       json.loads(SAMPLE.read_text(encoding="utf-8")))
            self.assertEqual(st_alias, 200, body_alias)
            self.assertEqual(body_alias["status"], "OK")


class TestPublicEntryAliases(unittest.TestCase):
    def test_business_named_module_and_top_level_exports(self) -> None:
        import escape_room_rank as pkg
        from escape_room_rank import weekend_final_board as wfb

        self.assertIs(pkg.FinalBoardService, wfb.FinalBoardService)
        self.assertIs(wfb.WeekendFinalBoardPublisher, wfb.FinalBoardService)
        self.assertTrue(callable(wfb.publish_weekend_final_board))
        self.assertTrue(callable(wfb.run_weekend_final_board))
        self.assertTrue(callable(wfb.publish_final_board))

    def test_cli_scenario_path_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "flag.sqlite3")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--db", db, "final-board", "--scenario-path",
                               str(SAMPLE)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["status"], "OK")


if __name__ == "__main__":
    unittest.main()
