import json
import os
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from test_p0 import Case, S

import contracts  # noqa: E402
import events  # noqa: E402
import run_state  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures/v3"
ART_A = "a" * 64
ART_B = "b" * 64
ART_C = "c" * 64


def make_evidence(task, attempt, artifact, checks, verifier="reviewer-1"):
    return {
        "task": task,
        "attempt": attempt,
        "artifact": artifact,
        "checks": checks,
        "verifier": verifier,
    }


class RuntimeV3(Case):
    def setUp(self):
        super().setUp()
        self.plan_path = FIXTURES / "plan.json"
        self.plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        self.evidence_valid = json.loads(
            (FIXTURES / "evidence_valid.json").read_text(encoding="utf-8")
        )
        self.legacy = json.loads(
            (FIXTURES / "legacy.json").read_text(encoding="utf-8")
        )
        self.settings = self.root / "settings.json"
        self.settings.write_text(
            json.dumps({"budget": {"max_cost_usd": 2}, "history": {"enabled": True}})
        )

    def v3(self, cmd, *args, run="r3", ok=True):
        return self.cli("run_state", cmd, run, *args, ok=ok)

    def init_v3(self, plan=None, *, run="r3", config_path=None):
        extra = ["--runtime-v3", "--plan", json.dumps(self.plan if plan is None else plan)]
        if config_path is not None:
            extra.extend(["--config", str(config_path)])
        return self.v3("init", *extra, run=run)

    def ledger_db(self):
        return self.root / ".local/state/multi-model-conductor/ledger.sqlite3"

    # ------------------------------------------------------------------
    # Four starter TDD cases + R1-R12 acceptance matrix
    # ------------------------------------------------------------------

    def test_r1_and_r7_verify_requires_evidence_and_matching_artifact(self):
        """R1 & R7: completed api stays awaiting_verification; verify without
        valid evidence / matching artifact / complete checks is rejected and
        never unlocks ui; valid verify unlocks ui."""
        init = self.init_v3()
        self.assertEqual(init["schema_version"], 3)
        self.assertEqual(init["seq"], 1)

        nxt = self.v3("next")
        self.assertEqual(nxt["seq"], 1)
        self.assertEqual(nxt["ready"], ["api"])
        self.assertEqual(nxt["slots"], 3)
        self.assertEqual(
            nxt["actions"],
            [{"kind": "propose_start", "task": "api", "reason": "dependencies_verified"}],
        )

        # Start, bind, complete api
        s = self.v3("start", "api", "--event-id", "ev-1", "--expected-seq", "1")
        self.assertEqual(s["seq"], 2)
        b = self.v3(
            "bind", "api", "--attempt", "1", "--host-id", "h-api-1",
            "--event-id", "ev-2", "--expected-seq", "2",
        )
        self.assertEqual(b["seq"], 3)
        c = self.v3(
            "complete", "api", "--attempt", "1", "--artifact", ART_A,
            "--event-id", "ev-3", "--expected-seq", "3",
        )
        self.assertEqual(c["seq"], 4)
        self.assertEqual(c["awaiting_verification"], ["api"])
        self.assertEqual(c["ready"], [])

        nxt2 = self.v3("next")
        self.assertEqual(nxt2["actions"], [{"kind": "verify", "task": "api", "reason": "awaiting_verification"}])

        # Starter failure case 1: verify without evidence/artifact MUST fail
        self.v3(
            "verify", "api", "--attempt", "1",
            "--event-id", "ev-v-missing", "--expected-seq", "4",
            ok=False,
        )
        # Missing evidence
        self.v3(
            "verify", "api", "--attempt", "1", "--artifact", ART_A,
            "--event-id", "ev-v-noev", "--expected-seq", "4",
            ok=False,
        )
        # Stale / mismatched recomputed artifact digest
        self.v3(
            "verify", "api", "--attempt", "1", "--artifact", ART_B,
            "--evidence", json.dumps(self.evidence_valid),
            "--event-id", "ev-v-stale-art", "--expected-seq", "4",
            ok=False,
        )
        # Missing required check / fail / inconclusive check
        bad_ev_missing = make_evidence("api", 1, ART_A, [])
        bad_ev_fail = make_evidence(
            "api", 1, ART_A, [{"id": "unit", "result": "fail", "ref": "run-1"}]
        )
        bad_ev_inc = make_evidence(
            "api", 1, ART_A, [{"id": "unit", "result": "inconclusive", "ref": "run-1"}]
        )
        for idx, bad_ev in enumerate([bad_ev_missing, bad_ev_fail, bad_ev_inc]):
            self.v3(
                "verify", "api", "--attempt", "1", "--artifact", ART_A,
                "--evidence", json.dumps(bad_ev),
                "--event-id", f"ev-v-bad-{idx}", "--expected-seq", "4",
                ok=False,
            )

        # ui MUST still be locked; seq MUST still be 4
        after_rejects = self.v3("resume")
        self.assertEqual(after_rejects["seq"], 4)
        self.assertEqual(after_rejects["ready"], [])
        self.assertEqual(after_rejects["statuses"]["api"], "completed")

        # Valid verify using evidence file path (verifying file path input works)
        v = self.v3(
            "verify", "api", "--attempt", "1", "--artifact", ART_A,
            "--evidence", str(FIXTURES / "evidence_valid.json"),
            "--event-id", "ev-4", "--expected-seq", "4",
        )
        self.assertEqual(v["seq"], 5)
        self.assertEqual(v["statuses"]["api"], "verified")
        self.assertEqual(v["ready"], ["ui"])

        # Next now proposes ui
        nxt3 = self.v3("next")
        self.assertEqual(nxt3["actions"][0]["kind"], "propose_start")
        self.assertEqual(nxt3["actions"][0]["task"], "ui")

    def test_r2_duplicate_complete_is_idempotent_and_rejects_modified_payload(self):
        """R2 & Starter failure case 2: duplicate complete notification charges
        once, records one event, never double-dispatches; reused event_id with
        different payload is rejected."""
        self.init_v3(config_path=self.settings)
        self.v3("start", "api", "--reserve", "1.00", "--event-id", "e1", "--expected-seq", "1")
        self.v3("bind", "api", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2")

        first = self.v3(
            "complete", "api", "--attempt", "1", "--artifact", ART_A, "--actual", "0.40",
            "--event-id", "e3", "--expected-seq", "3",
        )
        self.assertEqual(first["seq"], 4)
        self.assertEqual(first["spent_usd"], 0.4)
        self.assertFalse(first.get("duplicate", False))

        # Exact duplicate replay (even with old expected-seq=3 and formatted 0.400)
        dup = self.v3(
            "complete", "api", "--attempt", "1", "--artifact", ART_A, "--actual", "0.400",
            "--event-id", "e3", "--expected-seq", "3",
        )
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["event_seq"], 4)
        self.assertEqual(dup["seq"], 4)
        self.assertEqual(dup["spent_usd"], 0.4)
        self.assertEqual(dup["remaining_usd"], 1.6)

        # Reused event_id with modified payload MUST fail
        self.v3(
            "complete", "api", "--attempt", "1", "--artifact", ART_A, "--actual", "0.50",
            "--event-id", "e3", "--expected-seq", "3",
            ok=False,
        )

        # Verify DB has exactly 3 event rows (e1, e2, e3)
        conn = sqlite3.connect(self.ledger_db())
        self.addCleanup(conn.close)
        count = conn.execute("SELECT COUNT(*) FROM run_events WHERE run='r3'").fetchone()[0]
        self.assertEqual(count, 3)

        # Another run can reuse the same event_id 'e1' independently
        self.init_v3(run="r3-other", config_path=self.settings)
        other = self.v3(
            "start", "api", "--reserve", "0.50", "--event-id", "e1", "--expected-seq", "1",
            run="r3-other",
        )
        self.assertEqual(other["seq"], 2)

    def test_stale_start_rejected(self):
        """Starter failure case 3: start with stale expected-seq is rejected."""
        self.init_v3([
            {"id": "a", "role": "backend", "depends_on": [], "writes": ["src/a/"], "checks": ["u"]},
            {"id": "b", "role": "backend", "depends_on": [], "writes": ["src/b/"], "checks": ["u"]},
        ])
        self.v3("start", "a", "--event-id", "e1", "--expected-seq", "1")
        # Stale expected-seq=1 for new event_id e2 MUST fail
        self.v3("start", "b", "--event-id", "e2", "--expected-seq", "1", ok=False)
        snap = self.v3("resume")
        self.assertEqual(snap["seq"], 2)
        self.assertEqual(snap["statuses"]["b"], "pending")

    def test_r3_two_processes_compete_for_last_slot_and_budget(self):
        """R3: two concurrent OS processes competing for the last slot/budget;
        only one start succeeds and remaining_usd is never negative."""
        cfg = self.root / "tight.json"
        cfg.write_text(json.dumps({"budget": {"max_cost_usd": 1.5, "max_parallel_agents": 1}}))
        plan = [
            {"id": "a", "role": "backend", "depends_on": [], "writes": ["src/a/"], "checks": ["u"]},
            {"id": "b", "role": "backend", "depends_on": [], "writes": ["src/b/"], "checks": ["u"]},
        ]
        self.init_v3(plan, config_path=cfg)

        def race(item):
            tid, eid = item
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(S / "run_state.py"),
                    "start", "r3", tid, "--reserve", "1.2",
                    "--event-id", eid, "--expected-seq", "1",
                ],
                cwd=self.root,
                capture_output=True,
                text=True,
                env=dict(os.environ, HOME=str(self.root)),
            )
            return proc.returncode == 0

        with ThreadPoolExecutor(2) as ex:
            results = list(ex.map(race, [("a", "ev-a"), ("b", "ev-b")]))
        self.assertEqual(sum(results), 1)
        snap = self.v3("resume")
        self.assertEqual(snap["seq"], 2)
        self.assertEqual(len(snap["reconcile"]), 1)
        self.assertEqual(snap["reserved_usd"], 1.2)
        self.assertGreaterEqual(snap["remaining_usd"], 0.0)

        # Even with updated seq=2, the other task is blocked by slot AND budget
        loser = "b" if snap["statuses"]["a"] == "running" else "a"
        self.v3(
            "start", loser, "--reserve", "0.1",
            "--event-id", "ev-loser-seq2", "--expected-seq", "2",
            ok=False,
        )
        snap2 = self.v3("resume")
        self.assertEqual(snap2["seq"], 2)
        self.assertGreaterEqual(snap2["remaining_usd"], 0.0)

    def test_r4_crash_after_start_before_bind_requires_reconcile_and_blocks_redispatch(self):
        """R4: crash after start without bind -> next reports reconcile_unknown,
        keeps reserve, and suppresses new dispatch."""
        plan = [
            {"id": "a", "role": "backend", "depends_on": [], "writes": ["src/a/"], "checks": ["u"]},
            {"id": "b", "role": "backend", "depends_on": [], "writes": ["src/b/"], "checks": ["u"]},
        ]
        self.init_v3(plan, config_path=self.settings)
        self.v3("start", "a", "--reserve", "0.80", "--event-id", "e1", "--expected-seq", "1")

        # Unbound task a: next MUST emit reconcile_unknown and NOT propose_start b
        nxt = self.v3("next")
        self.assertEqual(nxt["reconcile"], ["a"])
        self.assertEqual(nxt["remaining_usd"], 1.2)
        self.assertEqual(nxt["actions"], [{"kind": "reconcile_unknown", "task": "a", "reason": "host_state_unknown"}])

        # Re-dispatching a AND direct starting independent b MUST both fail while a is unbound
        self.v3("start", "a", "--reserve", "0.80", "--event-id", "e2", "--expected-seq", "2", ok=False)
        self.v3("start", "b", "--reserve", "0.60", "--event-id", "e2b", "--expected-seq", "2", ok=False)
        self.assertEqual(self.v3("resume")["statuses"]["b"], "pending")

        # Once bound, b can be proposed and started in parallel
        self.v3("bind", "a", "--attempt", "1", "--host-id", "h-a", "--event-id", "e3", "--expected-seq", "2")
        nxt_bound = self.v3("next")
        self.assertEqual(
            nxt_bound["actions"],
            [{"kind": "propose_start", "task": "b", "reason": "dependencies_verified"}],
        )
        started_b = self.v3("start", "b", "--reserve", "0.60", "--event-id", "e4", "--expected-seq", "3")
        self.assertEqual(started_b["statuses"]["b"], "running")

    def test_r5_late_attempt1_result_cannot_overwrite_attempt2_and_settles_attempt1(self):
        """R5: attempt 1 fails with unknown cost; attempt 2 starts; late
        complete/bind/fail for attempt 1 is rejected without overwriting
        attempt 2; attempt 1's cost can still be settled via settle --attempt 1."""
        self.init_v3(config_path=self.settings)
        self.v3("start", "api", "--reserve", "0.70", "--event-id", "e1", "--expected-seq", "1")
        self.v3("bind", "api", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2")
        self.v3("fail", "api", "--attempt", "1", "--event-id", "e3", "--expected-seq", "3")

        # Start attempt 2
        self.v3("start", "api", "--reserve", "0.60", "--event-id", "e4", "--expected-seq", "4")
        self.v3("bind", "api", "--attempt", "2", "--host-id", "h2", "--event-id", "e5", "--expected-seq", "5")

        # Late complete / fail / bind for attempt 1 MUST be rejected
        self.v3(
            "complete", "api", "--attempt", "1", "--artifact", ART_A, "--actual", "0.20",
            "--event-id", "e6-late", "--expected-seq", "6",
            ok=False,
        )
        self.v3(
            "fail", "api", "--attempt", "1",
            "--event-id", "e6-late-fail", "--expected-seq", "6",
            ok=False,
        )
        snap = self.v3("resume", "--output", "verbose")
        self.assertEqual(snap["seq"], 6)
        self.assertEqual(snap["statuses"]["api"], "running")
        self.assertEqual(len(snap["tasks"]["api"]["attempts"]), 2)
        self.assertEqual(snap["tasks"]["api"]["attempts"][1]["host_id"], "h2")
        self.assertEqual(snap["unknown_charges"], 1)
        self.assertEqual(snap["unsettled_reserves_usd"], 0.7)

        # Settle attempt 1 late cost while attempt 2 is running
        settled = self.v3(
            "settle", "api", "--attempt", "1", "--actual", "0.25",
            "--event-id", "e6-settle", "--expected-seq", "6",
        )
        self.assertEqual(settled["seq"], 7)
        self.assertEqual(settled["unknown_charges"], 0)
        self.assertEqual(settled["unsettled_reserves_usd"], 0.0)
        self.assertEqual(settled["spent_usd"], 0.25)
        self.assertEqual(settled["reserved_usd"], 0.6)
        self.assertEqual(settled["remaining_usd"], 1.15)
        self.assertEqual(settled["statuses"]["api"], "running")

    def test_r6_unknown_charges_overrun_and_strict_budget_exhaustion(self):
        """R6: unknown charges stay preserved (never zeroed); overrun and
        exhausted strict budget block new starts while still allowing verify/settle."""
        plan = [
            {"id": "a", "role": "backend", "depends_on": [], "writes": ["src/a/"], "checks": ["u"]},
            {"id": "b", "role": "backend", "depends_on": [], "writes": ["src/b/"], "checks": ["u"]},
        ]
        self.init_v3(plan, config_path=self.settings)
        # Missing reserve under strict budget rejected
        self.v3("start", "a", "--event-id", "e0", "--expected-seq", "1", ok=False)
        # Over-budget reserve rejected
        self.v3("start", "a", "--reserve", "2.50", "--event-id", "e0b", "--expected-seq", "1", ok=False)

        # Exhaust full budget (2.00) on task a with unknown actual cost
        self.v3("start", "a", "--reserve", "2.00", "--event-id", "e1", "--expected-seq", "1")
        self.v3("bind", "a", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2")
        self.v3("complete", "a", "--attempt", "1", "--artifact", ART_A, "--event-id", "e3", "--expected-seq", "3")

        nxt = self.v3("next")
        self.assertEqual(nxt["unknown_charges"], 1)
        self.assertEqual(nxt["unsettled_reserves_usd"], 2.0)
        self.assertEqual(nxt["remaining_usd"], 0.0)
        # Verification is STILL allowed even though strict budget is exhausted; b is NOT proposed
        self.assertEqual(nxt["actions"], [{"kind": "verify", "task": "a", "reason": "awaiting_verification"}])

        # Trying to start b while strict budget is exhausted (even reserve=0) MUST fail
        self.v3("start", "b", "--reserve", "0", "--event-id", "e4-b", "--expected-seq", "4", ok=False)

        # Verify a succeeds even with 0 remaining budget
        ev_a = make_evidence("a", 1, ART_A, [{"id": "u", "result": "pass", "ref": "r-a"}])
        self.v3(
            "verify", "a", "--attempt", "1", "--artifact", ART_A,
            "--evidence", json.dumps(ev_a),
            "--event-id", "e4", "--expected-seq", "4",
        )
        # Now b cannot start because strict budget exhausted -> next reports failure, not wait
        nxt2 = self.v3("next")
        self.assertEqual(nxt2["actions"][0]["kind"], "report_failure")
        self.assertEqual(nxt2["unknown_charges"], 1)

        # Settle with overrun (> 2.00 reserve) still blocks new start even if cap weren't 0
        self.v3("settle", "a", "--attempt", "1", "--actual", "2.10", "--event-id", "e5", "--expected-seq", "5")
        self.v3("start", "b", "--reserve", "0.01", "--event-id", "e6", "--expected-seq", "6", ok=False)

    def test_r8_invalidate_downstream_chain_and_in_flight_stale_input(self):
        """R8 & Starter failure case 4: invalidating verified upstream marks
        affected chain stale while preserving independent docs; downstream
        cannot start until upstream re-executes and re-verifies; in-flight
        task retains host_id & reserve and transitions to stale on complete."""
        plan = [
            {"id": "api", "role": "backend", "depends_on": [], "writes": ["src/api/"], "checks": ["unit"]},
            {"id": "ui", "role": "frontend", "depends_on": ["api"], "writes": ["src/ui/"], "checks": ["e2e"]},
            {"id": "review", "role": "review", "depends_on": ["ui"], "writes": [], "checks": ["audit"]},
            {"id": "docs", "role": "implementation", "depends_on": [], "writes": ["docs/"], "checks": ["lint"]},
        ]
        self.init_v3(plan, config_path=self.settings)

        # Complete & verify api and docs
        seq = 1
        for tid, art, chk in [("api", ART_A, "unit"), ("docs", ART_B, "lint")]:
            self.v3("start", tid, "--reserve", "0.20", "--event-id", f"s-{tid}", "--expected-seq", str(seq)); seq += 1
            self.v3("bind", tid, "--attempt", "1", "--host-id", f"h-{tid}", "--event-id", f"b-{tid}", "--expected-seq", str(seq)); seq += 1
            self.v3("complete", tid, "--attempt", "1", "--artifact", art, "--actual", "0.10", "--event-id", f"c-{tid}", "--expected-seq", str(seq)); seq += 1
            ev = make_evidence(tid, 1, art, [{"id": chk, "result": "pass", "ref": f"ref-{tid}"}])
            self.v3("verify", tid, "--attempt", "1", "--artifact", art, "--evidence", json.dumps(ev), "--event-id", f"v-{tid}", "--expected-seq", str(seq)); seq += 1

        # Start and bind ui (in-flight when api is invalidated!)
        self.v3("start", "ui", "--reserve", "0.30", "--event-id", "s-ui", "--expected-seq", str(seq)); seq += 1
        self.v3("bind", "ui", "--attempt", "1", "--host-id", "h-ui", "--event-id", "b-ui", "--expected-seq", str(seq)); seq += 1

        # Invalidate api
        inv = self.v3("invalidate", "api", "--event-id", "inv-api", "--expected-seq", str(seq)); seq += 1
        self.assertEqual(inv["invalidated"], ["api", "review", "ui"])
        self.assertEqual(inv["changed"], ["api", "ui"])
        self.assertEqual(inv["statuses"]["api"], "stale")
        self.assertEqual(inv["statuses"]["ui"], "running")  # still in flight!
        self.assertEqual(inv["statuses"]["review"], "pending")
        self.assertEqual(inv["statuses"]["docs"], "verified")  # independent untouched!
        self.assertEqual(inv["reserved_usd"], 0.3)  # ui reserve kept!

        # Direct verify on stale api MUST fail
        ev_api = make_evidence("api", 1, ART_A, [{"id": "unit", "result": "pass", "ref": "ref-api"}])
        self.v3(
            "verify", "api", "--attempt", "1", "--artifact", ART_A,
            "--evidence", json.dumps(ev_api),
            "--event-id", "v-stale-api", "--expected-seq", str(seq),
            ok=False,
        )

        # Unknown-model tasks are never collected even after verification/invalidation
        self.cli("history", "collect", "r3", "--config", self.settings)
        self.assertEqual(self.cli("history", "report"), [])

        # In-flight ui finishes -> because stale_input is set, transitions to stale (NOT completed)
        ui_done = self.v3(
            "complete", "ui", "--attempt", "1", "--artifact", ART_C, "--actual", "0.15",
            "--event-id", "c-ui", "--expected-seq", str(seq),
        ); seq += 1
        self.assertEqual(ui_done["statuses"]["ui"], "stale")
        self.assertEqual(ui_done["awaiting_verification"], [])

        # Starting downstream ui while api is still stale MUST fail (Starter failure case 4)
        self.v3("start", "ui", "--reserve", "0.20", "--event-id", "s-ui-early", "--expected-seq", str(seq), ok=False)

        # next proposes reverify for api ONLY (not ui)
        nxt = self.v3("next")
        self.assertEqual(nxt["actions"], [{"kind": "reverify", "task": "api", "reason": "stale_inputs"}])

        # Restricted re-execution of api (attempt 2, within max_retries_per_task=1)
        self.v3("start", "api", "--reserve", "0.20", "--event-id", "s-api-2", "--expected-seq", str(seq)); seq += 1
        self.v3("bind", "api", "--attempt", "2", "--host-id", "h-api-2", "--event-id", "b-api-2", "--expected-seq", str(seq)); seq += 1
        self.v3("complete", "api", "--attempt", "2", "--artifact", ART_C, "--actual", "0.12", "--event-id", "c-api-2", "--expected-seq", str(seq)); seq += 1
        ev_api2 = make_evidence("api", 2, ART_C, [{"id": "unit", "result": "pass", "ref": "ref-api-2"}])
        self.v3("verify", "api", "--attempt", "2", "--artifact", ART_C, "--evidence", json.dumps(ev_api2), "--event-id", "v-api-2", "--expected-seq", str(seq)); seq += 1

        # Now ui can re-execute (attempt 2)!
        nxt2 = self.v3("next")
        self.assertEqual(nxt2["actions"], [{"kind": "reverify", "task": "ui", "reason": "stale_inputs"}])

        # If api is invalidated a SECOND time, retries are exhausted (2 attempts > max_retries=1)
        self.v3("invalidate", "api", "--event-id", "inv-api-2", "--expected-seq", str(seq)); seq += 1
        self.v3("start", "api", "--reserve", "0.10", "--event-id", "s-api-3", "--expected-seq", str(seq), ok=False)
        nxt3 = self.v3("next")
        self.assertEqual(nxt3["actions"][0]["kind"], "report_failure")

    def test_r9_simulated_crash_before_record_event_rolls_back_atomically(self):
        """R9: crash right before record_event commits neither runs nor run_events."""
        self.init_v3(config_path=self.settings)

        parser = run_state.build_parser()
        args = parser.parse_args([
            "start", "r3", "api", "--reserve", "0.50",
            "--event-id", "ev-crash", "--expected-seq", "1",
        ])

        with patch.dict(os.environ, {"HOME": str(self.root)}):
            with patch.object(events, "record_event", side_effect=RuntimeError("simulated crash")):
                with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                    run_state.execute_command(args)

        # Fresh connection verifies zero partial commit in both tables
        conn = sqlite3.connect(self.ledger_db())
        self.addCleanup(conn.close)
        state = json.loads(conn.execute("SELECT data FROM runs WHERE id='r3'").fetchone()[0])
        ev_count = conn.execute("SELECT COUNT(*) FROM run_events WHERE run='r3'").fetchone()[0]
        self.assertEqual(state["seq"], 1)
        self.assertEqual(state["tasks"]["api"]["status"], "pending")
        self.assertEqual(state["tasks"]["api"]["attempts"], [])
        self.assertEqual(ev_count, 0)

        # After recovery, re-running the exact same command succeeds cleanly
        ok_res = self.v3("start", "api", "--reserve", "0.50", "--event-id", "ev-crash", "--expected-seq", "1")
        self.assertEqual(ok_res["seq"], 2)
        self.assertEqual(ok_res["statuses"]["api"], "running")

    def test_r10_v2_legacy_compatibility_and_no_silent_upgrade(self):
        """R10: legacy V2 ledger fixture continues on V2 path without V3 flags;
        V3-only commands reject V2 runs and never silently upgrade them."""
        # Seed SQLite directly with frozen synthetic legacy.json fixture
        db_path = self.ledger_db()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS samples (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO runs VALUES (?, ?)",
            (self.legacy["run"], json.dumps(self.legacy["state"])),
        )
        conn.commit()
        conn.close()

        # V2 resume works identically without schema_version or seq
        res = self.cli("run_state", "resume", "legacy-demo")
        self.assertNotIn("schema_version", res)
        self.assertNotIn("seq", res)
        self.assertEqual(res["reconcile"], ["api"])
        self.assertEqual(res["reserved_usd"], 0.5)

        # V3-only commands reject V2 runs and do NOT upgrade them
        self.cli("run_state", "next", "legacy-demo", ok=False)
        self.cli(
            "run_state", "invalidate", "legacy-demo", "api",
            "--event-id", "ev-1", "--expected-seq", "1",
            ok=False,
        )

        # V2 complete & verify without --event-id/--artifact/--evidence still work
        self.cli("run_state", "complete", "legacy-demo", "api", "--actual", "0.25")
        v2_done = self.cli("run_state", "verify", "legacy-demo", "api")
        self.assertEqual(v2_done["statuses"]["api"], "verified")
        self.assertEqual(v2_done["ready"], ["ui"])
        self.assertNotIn("schema_version", v2_done)

    def test_r11_unintegrated_nested_dispatch_disabled_without_changing_v2_defaults(self):
        """R11: V3 Phase 1 disables unintegrated nested sub-delegation and
        reports inability to enforce shared quotas, while default.json stays unchanged."""
        import common

        # V2 default.json remains untouched (subdelegation.enabled == True)
        self.assertTrue(common.config()["subdelegation"]["enabled"])

        init = self.init_v3()
        self.assertFalse(init["subdelegation_authorized"])
        self.assertEqual(
            init["subdelegation_reason"],
            "unintegrated_nested_dispatch_disabled_in_v3_phase1",
        )

        resumed = self.v3("resume")
        self.assertFalse(resumed["subdelegation_authorized"])
        self.assertEqual(
            resumed["subdelegation_reason"],
            "unintegrated_nested_dispatch_disabled_in_v3_phase1",
        )

        nxt = self.v3("next")
        self.assertFalse(nxt["subdelegation_authorized"])
        self.assertEqual(
            nxt["subdelegation_reason"],
            "unintegrated_nested_dispatch_disabled_in_v3_phase1",
        )

    def test_r12_retries_exhausted_and_all_cancelled_report_explicit_failure(self):
        """R12: retries exhausted or all tasks cancelled report failure with
        clear reason; no infinite wait and no false done."""
        # Case 1: Retries exhausted
        self.init_v3(run="r-exhaust")
        self.v3("start", "api", "--event-id", "e1", "--expected-seq", "1", run="r-exhaust")
        self.v3("bind", "api", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2", run="r-exhaust")
        self.v3("fail", "api", "--attempt", "1", "--event-id", "e3", "--expected-seq", "3", run="r-exhaust")
        self.v3("start", "api", "--event-id", "e4", "--expected-seq", "4", run="r-exhaust")
        self.v3("bind", "api", "--attempt", "2", "--host-id", "h2", "--event-id", "e5", "--expected-seq", "5", run="r-exhaust")
        self.v3("fail", "api", "--attempt", "2", "--event-id", "e6", "--expected-seq", "6", run="r-exhaust")
        nxt_ex = self.v3("next", run="r-exhaust")
        self.assertEqual(nxt_ex["actions"][0]["kind"], "report_failure")
        self.assertIn("retries_exhausted", " ".join(nxt_ex["actions"][0].get("details", [])))

        # Case 2: All cancelled
        self.init_v3(run="r-cancel")
        self.v3("cancel", "api", "--event-id", "c1", "--expected-seq", "1", run="r-cancel")
        self.v3("cancel", "ui", "--event-id", "c2", "--expected-seq", "2", run="r-cancel")
        nxt_can = self.v3("next", run="r-cancel")
        self.assertEqual(nxt_can["actions"][0]["kind"], "report_failure")
        self.assertIn("cancelled", " ".join(nxt_can["actions"][0].get("details", [])))

    # ------------------------------------------------------------------
    # Additional V3 write-conflict, add, and history regression tests
    # ------------------------------------------------------------------

    def test_write_conflict_blocks_concurrent_start_but_allows_serial_and_non_overlapping(self):
        plan = [
            {"id": "a", "role": "backend", "depends_on": [], "writes": ["src/a/"], "checks": ["u"]},
            {"id": "b", "role": "backend", "depends_on": [], "writes": ["src/a/sub.py"], "checks": ["u"]},
            {"id": "c", "role": "backend", "depends_on": [], "writes": ["src/ab/"], "checks": ["u"]},
            {"id": "d", "role": "review", "depends_on": ["a"], "writes": ["src/a/"], "checks": ["u"]},
        ]
        self.init_v3(plan)
        s_a = self.v3("start", "a", "--event-id", "e1", "--expected-seq", "1")
        self.assertEqual(s_a["statuses"]["a"], "running")
        self.v3("bind", "a", "--attempt", "1", "--host-id", "ha", "--event-id", "e2", "--expected-seq", "2")
        # Conflicting b MUST fail while a is active
        self.v3("start", "b", "--event-id", "e3-b", "--expected-seq", "3", ok=False)
        self.assertEqual(self.v3("resume")["statuses"]["b"], "pending")
        # Non-overlapping src/ab/ succeeds in parallel and is bound
        s_c = self.v3("start", "c", "--event-id", "e3-c", "--expected-seq", "3")
        self.assertEqual(s_c["statuses"]["c"], "running")
        self.v3("bind", "c", "--attempt", "1", "--host-id", "hc", "--event-id", "e4-c", "--expected-seq", "4")
        # Complete & verify a -> now serial dependent d can start, while conflicting b stays blocked
        self.v3("complete", "a", "--attempt", "1", "--artifact", ART_A, "--event-id", "e5", "--expected-seq", "5")
        ev_a = make_evidence("a", 1, ART_A, [{"id": "u", "result": "pass", "ref": "ref-a"}])
        self.v3("verify", "a", "--attempt", "1", "--artifact", ART_A, "--evidence", json.dumps(ev_a), "--event-id", "e6", "--expected-seq", "6")
        s_d = self.v3("start", "d", "--event-id", "e7", "--expected-seq", "7")
        self.assertEqual(s_d["statuses"]["d"], "running")
        self.v3("bind", "d", "--attempt", "1", "--host-id", "hd", "--event-id", "e8", "--expected-seq", "8")
        self.v3("start", "b", "--event-id", "e9", "--expected-seq", "9", ok=False)
        self.assertEqual(self.v3("resume")["statuses"]["b"], "pending")

    def test_duplicate_json_keys_rejected_in_evidence_and_plan(self):
        """F1-M1: duplicate JSON keys cannot smuggle a passing check over a failing check."""
        # Duplicate key in V3 init plan rejected
        dup_plan = '[{"id":"api","id":"api","role":"backend","depends_on":[],"writes":[],"checks":["u"]}]'
        self.v3("init", "--runtime-v3", "--plan", dup_plan, run="r-dup-plan", ok=False)

        self.init_v3()
        self.v3("start", "api", "--event-id", "e1", "--expected-seq", "1")
        self.v3("bind", "api", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2")
        self.v3("complete", "api", "--attempt", "1", "--artifact", ART_A, "--event-id", "e3", "--expected-seq", "3")

        dup_evidence = (
            '{"task":"api","attempt":1,"artifact":"' + ART_A + '",'
            '"checks":[{"id":"unit","result":"fail","result":"pass","ref":"r1"}],'
            '"verifier":"reviewer-1"}'
        )
        # Rejected inline
        self.v3(
            "verify", "api", "--attempt", "1", "--artifact", ART_A,
            "--evidence", dup_evidence, "--event-id", "e4-inline", "--expected-seq", "4",
            ok=False,
        )
        # Rejected via file
        ev_file = self.root / "dup_ev.json"
        ev_file.write_text(dup_evidence, encoding="utf-8")
        self.v3(
            "verify", "api", "--attempt", "1", "--artifact", ART_A,
            "--evidence", str(ev_file), "--event-id", "e4-file", "--expected-seq", "4",
            ok=False,
        )
        snap = self.v3("resume")
        self.assertEqual(snap["seq"], 4)
        self.assertEqual(snap["statuses"]["api"], "completed")
        self.assertEqual(snap["ready"], [])

    def test_history_retraction_on_invalidate_and_rollback_and_tampered_verification(self):
        """F1-M2 / F2-Major 1 / F1-m4: pre-invalidation collected samples are
        retracted atomically on invalidate, independent samples stay, re-verified
        retry is recorded accurately, and malformed verification records are skipped."""
        plan = [
            {"id": "api", "role": "backend", "model": "demo-m1", "difficulty": 4, "effort": "high",
             "depends_on": [], "writes": ["src/api/"], "checks": ["unit"]},
            {"id": "ui", "role": "frontend", "model": "demo-m2", "difficulty": 3, "effort": "medium",
             "depends_on": ["api"], "writes": ["src/ui/"], "checks": ["e2e"]},
            {"id": "docs", "role": "implementation", "model": "demo-m3", "difficulty": 2, "effort": "low",
             "depends_on": [], "writes": ["docs/"], "checks": ["lint"]},
        ]
        self.init_v3(plan, config_path=self.settings)

        seq = 1
        for tid, art, chk in [("api", ART_A, "unit"), ("ui", ART_B, "e2e"), ("docs", ART_C, "lint")]:
            self.v3("start", tid, "--reserve", "0.2", "--event-id", f"s-{tid}", "--expected-seq", str(seq)); seq += 1
            self.v3("bind", tid, "--attempt", "1", "--host-id", f"h-{tid}", "--event-id", f"b-{tid}", "--expected-seq", str(seq)); seq += 1
            self.v3("complete", tid, "--attempt", "1", "--artifact", art, "--actual", "0.1", "--event-id", f"c-{tid}", "--expected-seq", str(seq)); seq += 1
            ev = make_evidence(tid, 1, art, [{"id": chk, "result": "pass", "ref": f"r-{tid}"}])
            self.v3("verify", tid, "--attempt", "1", "--artifact", art, "--evidence", json.dumps(ev), "--event-id", f"v-{tid}", "--expected-seq", str(seq)); seq += 1

        # Collect BEFORE invalidate -> 3 samples
        self.assertEqual(self.cli("history", "collect", "r3", "--config", self.settings)["added"], 3)
        self.assertEqual(len(self.cli("history", "report")), 3)

        # Simulated crash during invalidate rolls back BOTH runs and sample retraction
        parser = run_state.build_parser()
        crash_args = parser.parse_args(
            ["invalidate", "r3", "api", "--event-id", "inv-crash", "--expected-seq", str(seq)]
        )
        with patch.dict(os.environ, {"HOME": str(self.root)}):
            with patch.object(events, "record_event", side_effect=RuntimeError("crash")):
                with self.assertRaisesRegex(RuntimeError, "crash"):
                    run_state.execute_command(crash_args)
        self.assertEqual(len(self.cli("history", "report")), 3)

        # Real invalidate retracts api and ui samples while preserving docs
        inv = self.v3("invalidate", "api", "--event-id", "inv-real", "--expected-seq", str(seq)); seq += 1
        self.assertEqual(inv["invalidated"], ["api", "ui"])
        self.assertEqual(inv["changed"], ["api", "ui"])
        rep_after_inv = self.cli("history", "report")
        self.assertEqual([r["model"] for r in rep_after_inv], ["demom3"])

        # Re-collecting while stale adds 0
        self.assertEqual(self.cli("history", "collect", "r3", "--config", self.settings)["added"], 0)

        # Re-execute & re-verify api -> collected with retries=1, first_pass=0.0, total usd=0.25
        self.v3("start", "api", "--reserve", "0.2", "--event-id", "s-api-2", "--expected-seq", str(seq)); seq += 1
        self.v3("bind", "api", "--attempt", "2", "--host-id", "h-api-2", "--event-id", "b-api-2", "--expected-seq", str(seq)); seq += 1
        self.v3("complete", "api", "--attempt", "2", "--artifact", ART_B, "--actual", "0.15", "--event-id", "c-api-2", "--expected-seq", str(seq)); seq += 1
        ev2 = make_evidence("api", 2, ART_B, [{"id": "unit", "result": "pass", "ref": "r-api-2"}])
        self.v3("verify", "api", "--attempt", "2", "--artifact", ART_B, "--evidence", json.dumps(ev2), "--event-id", "v-api-2", "--expected-seq", str(seq)); seq += 1

        self.assertEqual(self.cli("history", "collect", "r3", "--config", self.settings)["added"], 1)
        by_model = {r["model"]: r for r in self.cli("history", "report")}
        self.assertEqual(by_model["demom1"]["first_pass_rate"], 0.0)
        self.assertEqual(by_model["demom1"]["avg_retries"], 1.0)
        self.assertAlmostEqual(by_model["demom1"]["avg_known_usd"], 0.25)

        # Tampered verification record in DB is rejected by history.collect
        conn = sqlite3.connect(self.ledger_db())
        st = json.loads(conn.execute("SELECT data FROM runs WHERE id='r3'").fetchone()[0])
        st["tasks"]["docs"]["attempts"][-1]["verification"] = {"artifact": "f" * 64}
        conn.execute("UPDATE runs SET data=? WHERE id='r3'", (json.dumps(st),))
        conn.commit()
        conn.close()
        self.cli("history", "collect", "r3", "--config", self.settings)
        self.assertNotIn("demom3", {r["model"] for r in self.cli("history", "report")})

    def test_cross_version_evidence_free_verified_blocked_and_state_dir_isolation(self):
        """F2-Major 3: V3 detects verified task missing valid verification record
        and supports CONDUCTOR_STATE_DIR isolation."""
        self.init_v3()
        self.v3("start", "api", "--event-id", "e1", "--expected-seq", "1")
        self.v3("bind", "api", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2")
        self.v3("complete", "api", "--attempt", "1", "--artifact", ART_A, "--event-id", "e3", "--expected-seq", "3")

        # Simulate legacy CLI mutating V3 ledger to verified without verification evidence
        conn = sqlite3.connect(self.ledger_db())
        st = json.loads(conn.execute("SELECT data FROM runs WHERE id='r3'").fetchone()[0])
        st["tasks"]["api"]["status"] = "verified"
        conn.execute("UPDATE runs SET data=? WHERE id='r3'", (json.dumps(st),))
        conn.commit()
        conn.close()

        nxt = self.v3("next")
        self.assertEqual(
            nxt["actions"],
            [{"kind": "reconcile_unknown", "task": "api", "reason": "verified_without_valid_evidence"}],
        )
        self.assertEqual(nxt["ready"], [])
        self.v3("start", "ui", "--event-id", "e4", "--expected-seq", "4", ok=False)

        # CONDUCTOR_STATE_DIR isolates ledger file away from ~/.local/state
        custom_state = self.root / "isolated-v3-state"
        env = dict(os.environ, HOME=str(self.root), CONDUCTOR_STATE_DIR=str(custom_state))
        proc = subprocess.run(
            [
                sys.executable, "-B", str(S / "run_state.py"),
                "init", "iso-run", "--runtime-v3", "--plan", json.dumps(self.plan),
            ],
            cwd=self.root, capture_output=True, text=True, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((custom_state / "ledger.sqlite3").is_file())
        # Original HOME ledger does NOT contain iso-run
        self.v3("resume", run="iso-run", ok=False)

    def test_v3_flag_whitelist_safe_evidence_file_and_leading_dash_task_id(self):
        """F1-m1 / F1-m2 / F1-m3 / F2-Minor 5: strict flag whitelist, safe
        evidence file loading, RecursionError guard, and --task-id for '--'."""
        self.init_v3()
        # Irrelevant flags rejected on V3 commands
        self.v3("next", "--output", "compact", ok=False)
        self.v3("start", "api", "--host-id", "h1", "--event-id", "e1", "--expected-seq", "1", ok=False)
        self.v3("start", "api", "--actual", "0.1", "--event-id", "e1", "--expected-seq", "1", ok=False)
        self.v3("add", "--plan", '[{"id":"d","role":"backend","depends_on":[],"writes":[],"checks":["u"]}]',
                "--reserve", "0.1", "--event-id", "e1", "--expected-seq", "1", ok=False)

        self.v3("start", "api", "--event-id", "e1", "--expected-seq", "1")
        self.v3("bind", "api", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2")
        self.v3("complete", "api", "--attempt", "1", "--artifact", ART_A, "--evidence", "{}",
                "--event-id", "e3", "--expected-seq", "3", ok=False)
        self.v3("complete", "api", "--attempt", "1", "--artifact", ART_A,
                "--event-id", "e3", "--expected-seq", "3")
        self.v3("verify", "api", "--attempt", "1", "--artifact", ART_A,
                "--evidence", json.dumps(self.evidence_valid), "--actual", "0.1",
                "--event-id", "e4", "--expected-seq", "4", ok=False)

        # Non-regular file (FIFO) and deeply nested JSON rejected cleanly without hang/traceback
        fifo = self.root / "ev.fifo"
        os.mkfifo(fifo)
        self.v3(
            "verify", "api", "--attempt", "1", "--artifact", ART_A,
            "--evidence", str(fifo), "--event-id", "e4-fifo", "--expected-seq", "4",
            ok=False,
        )
        deep_json = "[" * 1200 + "]" * 1200
        self.v3(
            "verify", "api", "--attempt", "1", "--artifact", ART_A,
            "--evidence", deep_json, "--event-id", "e4-deep", "--expected-seq", "4",
            ok=False,
        )

        # Leading-dash opaque task ID '--' works via --task-id=--
        dash_plan = [{"id": "--", "role": "backend", "depends_on": [], "writes": [], "checks": ["u"]}]
        self.init_v3(dash_plan, run="r-dash")
        self.assertEqual(self.v3("next", run="r-dash")["actions"][0]["task"], "--")
        started = self.v3("start", "--task-id=--", "--event-id", "d1", "--expected-seq", "1", run="r-dash")
        self.assertEqual(started["statuses"]["--"], "running")
        self.v3("bind", "--task-id=--", "--attempt", "1", "--host-id", "hd", "--event-id", "d2", "--expected-seq", "2", run="r-dash")
        self.v3("complete", "--task-id=--", "--attempt", "1", "--artifact", ART_A, "--event-id", "d3", "--expected-seq", "3", run="r-dash")
        ev_dash = make_evidence("--", 1, ART_A, [{"id": "u", "result": "pass", "ref": "rd"}])
        verified = self.v3(
            "verify", "--task-id=--", "--attempt", "1", "--artifact", ART_A,
            "--evidence", json.dumps(ev_dash), "--event-id", "d4", "--expected-seq", "4",
            run="r-dash",
        )
        self.assertEqual(verified["statuses"]["--"], "verified")

    def test_budget_boundaries_overruns_next_readonly_and_v2_arg_tolerance(self):
        """F2-Minor 1 / F2-Minor 6: micro-USD bounds, complete/fail/cancel overruns,
        next read-only invariant, and V2 extra-arg tolerance."""
        # next is strictly read-only (no seq increment, 0 event rows)
        self.init_v3(config_path=self.settings)
        nxt1 = self.v3("next")
        nxt2 = self.v3("next")
        self.assertEqual(nxt1, nxt2)
        self.assertEqual(nxt1["seq"], 1)
        conn = sqlite3.connect(self.ledger_db())
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM run_events WHERE run='r3'").fetchone()[0], 0)

        # Micro-USD boundaries: 7 decimals rejected; 1 micro-USD over cap rejected; exact cap accepted
        self.v3("start", "api", "--reserve", "0.0000001", "--event-id", "b0", "--expected-seq", "1", ok=False)
        self.v3("start", "api", "--reserve", "2.000001", "--event-id", "b1", "--expected-seq", "1", ok=False)
        exact = self.v3("start", "api", "--reserve", "2.000000", "--event-id", "b2", "--expected-seq", "1")
        self.assertEqual(exact["remaining_usd"], 0.0)

        # Overrun via complete, fail, cancel each blocks new strict-cap dispatch
        for outcome in ("complete", "fail", "cancel"):
            rname = f"r-over-{outcome}"
            plan = [
                {"id": "a", "role": "backend", "depends_on": [], "writes": ["src/a/"], "checks": ["u"]},
                {"id": "b", "role": "backend", "depends_on": [], "writes": ["src/b/"], "checks": ["u"]},
            ]
            self.init_v3(plan, run=rname, config_path=self.settings)
            self.v3("start", "a", "--reserve", "0.50", "--event-id", "e1", "--expected-seq", "1", run=rname)
            self.v3("bind", "a", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2", run=rname)
            extra = ["--artifact", ART_A] if outcome == "complete" else []
            self.v3(outcome, "a", "--attempt", "1", *extra, "--actual", "0.60", "--event-id", "e3", "--expected-seq", "3", run=rname)
            self.v3("start", "b", "--reserve", "0.10", "--event-id", "e4", "--expected-seq", "4", run=rname, ok=False)

        # V2 init / add keep baseline extra-arg tolerance
        self.cli("run_state", "init", "v2-tol", "ignored-pos", "--attempt", "1", "--plan", '[{"id":"a"}]')
        added = self.cli("run_state", "add", "v2-tol", "ignored-pos", "--plan", '[{"id":"b"}]')
        self.assertEqual(sorted(added["statuses"]), ["a", "b"])

    def test_r2_stored_verification_tampering_rejected_uniformly(self):
        """F1-R2 Major 1 & 2 / F2-NEW-1: tampered stored verification records
        (zeroed digest, blank ref, bool attempt, invalid verifier, extra field,
        unhashable check id) all trigger reconcile_unknown, block dependent start,
        and retract/skip history samples without crashing."""
        import hashlib

        plan = [
            {"id": "api", "role": "backend", "model": "demo-m1", "difficulty": 4, "effort": "high",
             "depends_on": [], "writes": ["src/api/"], "checks": ["unit"]},
            {"id": "ui", "role": "frontend", "model": "demo-m2", "difficulty": 3, "effort": "medium",
             "depends_on": ["api"], "writes": ["src/ui/"], "checks": ["e2e"]},
        ]

        def recompute_digest(ver):
            body = {k: ver[k] for k in ("task", "attempt", "artifact", "checks", "verifier")}
            return hashlib.sha256(
                json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")
            ).hexdigest()

        mutations = [
            ("zeroed_digest", lambda v: v.update(evidence_digest="0" * 64)),
            ("blank_ref", lambda v: (v["checks"][0].update(ref="   "), v.update(evidence_digest=recompute_digest(v)))),
            ("bool_attempt", lambda v: (v.update(attempt=True), v.update(evidence_digest=recompute_digest(v)))),
            ("invalid_verifier", lambda v: (v.update(verifier="bad verifier!"), v.update(evidence_digest=recompute_digest(v)))),
            ("extra_field", lambda v: v.update(smuggled="x")),
            ("unhashable_check_id", lambda v: v["checks"][0].update(id=[])),
        ]

        for idx, (label, mutate) in enumerate(mutations):
            with self.subTest(mutation=label):
                rname = f"r-tamper-{idx}"
                self.init_v3(plan, run=rname, config_path=self.settings)
                self.v3("start", "api", "--reserve", "0.2", "--event-id", "e1", "--expected-seq", "1", run=rname)
                self.v3("bind", "api", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2", run=rname)
                self.v3("complete", "api", "--attempt", "1", "--artifact", ART_A, "--actual", "0.1", "--event-id", "e3", "--expected-seq", "3", run=rname)
                ev = make_evidence("api", 1, ART_A, [{"id": "unit", "result": "pass", "ref": "ref-1"}])
                self.v3("verify", "api", "--attempt", "1", "--artifact", ART_A, "--evidence", json.dumps(ev), "--event-id", "e4", "--expected-seq", "4", run=rname)
                # Collect valid sample first
                self.assertEqual(self.cli("history", "collect", rname, "--config", self.settings)["added"], 1)

                # Mutate stored verification directly in SQLite
                conn = sqlite3.connect(self.ledger_db())
                st = json.loads(conn.execute("SELECT data FROM runs WHERE id=?", (rname,)).fetchone()[0])
                mutate(st["tasks"]["api"]["attempts"][-1]["verification"])
                conn.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(st), rname))
                conn.commit()
                conn.close()

                # next must emit reconcile_unknown (never done or error)
                nxt = self.v3("next", run=rname)
                self.assertEqual(
                    nxt["actions"],
                    [{"kind": "reconcile_unknown", "task": "api", "reason": "verified_without_valid_evidence"}],
                )
                # dependent start must be blocked
                self.v3("start", "ui", "--reserve", "0.2", "--event-id", "e5", "--expected-seq", "5", run=rname, ok=False)
                # history collect must retract previous sample cleanly without raising TypeError
                self.assertEqual(self.cli("history", "collect", rname, "--config", self.settings)["added"], 0)
                self.cli("history", "reset", "--apply")

    def test_r2_explicit_unknown_host_recovery_and_cli_ambiguity_and_depth_and_retract(self):
        """F1-R2 Major 3, Minor 1/2/3 & F2-NEW-2: explicit unknown host recovery,
        boundary recursion depth, duplicate/abbreviated CLI flags, and changed-only
        sample retraction on invalidate."""
        plan = [
            {"id": "a", "role": "backend", "model": "demo-m1", "depends_on": [], "writes": ["src/a/"], "checks": ["u"]},
            {"id": "b", "role": "backend", "model": "demo-m2", "depends_on": [], "writes": ["src/b/"], "checks": ["u"]},
        ]

        # 1. Explicit unknown host representations recover cleanly via bind
        cases = [
            ("empty_host_id", lambda st: st["tasks"]["a"]["attempts"][-1].update(host_id=""), "h-new"),
            ("null_host_id", lambda st: st["tasks"]["a"]["attempts"][-1].update(host_id=None), "h-new"),
            ("attempt_unknown_bound", lambda st: st["tasks"]["a"]["attempts"][-1].update(host_id="h-orig", host_state="unknown"), "h-orig"),
            ("task_unknown_bound", lambda st: (st["tasks"]["a"]["attempts"][-1].update(host_id="h-orig"), st["tasks"]["a"].update(host_state="unknown")), "h-orig"),
        ]
        for idx, (label, mutate, bind_host) in enumerate(cases):
            with self.subTest(case=label):
                rname = f"r-unk-{idx}"
                self.init_v3(plan, run=rname)
                self.v3("start", "a", "--event-id", "e1", "--expected-seq", "1", run=rname)
                conn = sqlite3.connect(self.ledger_db())
                st = json.loads(conn.execute("SELECT data FROM runs WHERE id=?", (rname,)).fetchone()[0])
                mutate(st)
                conn.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(st), rname))
                conn.commit()
                conn.close()

                # Before bind: next reports reconcile_unknown and direct start b is blocked
                self.assertEqual(self.v3("next", run=rname)["actions"][0]["kind"], "reconcile_unknown")
                self.v3("start", "b", "--event-id", "e2-blk", "--expected-seq", "2", run=rname, ok=False)

                # If already bound with h-orig, replacing with a DIFFERENT host must fail
                if bind_host == "h-orig":
                    self.v3("bind", "a", "--attempt", "1", "--host-id", "h-wrong", "--event-id", "e2-bad", "--expected-seq", "2", run=rname, ok=False)

                # Confirmed bind clears unknown state and allows independent b
                self.v3("bind", "a", "--attempt", "1", "--host-id", bind_host, "--event-id", "e2-ok", "--expected-seq", "2", run=rname)
                nxt = self.v3("next", run=rname)
                self.assertEqual(nxt["actions"], [{"kind": "propose_start", "task": "b", "reason": "dependencies_verified"}])
                self.v3("start", "b", "--event-id", "e3", "--expected-seq", "3", run=rname)

        # 2. Boundary JSON depth (991) fails cleanly without Traceback on verify and add
        self.init_v3(run="r-depth")
        self.v3("start", "api", "--event-id", "e1", "--expected-seq", "1", run="r-depth")
        self.v3("bind", "api", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2", run="r-depth")
        self.v3("complete", "api", "--attempt", "1", "--artifact", ART_A, "--event-id", "e3", "--expected-seq", "3", run="r-depth")
        depth_991 = "[" * 991 + "]" * 991
        self.v3(
            "verify", "api", "--attempt", "1", "--artifact", ART_A,
            "--evidence", depth_991, "--event-id", "e4-d", "--expected-seq", "4",
            run="r-depth", ok=False,
        )
        self.v3(
            "add", "--plan", depth_991, "--event-id", "e4-add", "--expected-seq", "4",
            run="r-depth", ok=False,
        )

        # 3. Ambiguous abbreviated flags & repeated singleton options rejected
        self.v3(
            "start", "--task-id=api", "--task=ui", "--event-id", "e5", "--expected-seq", "4",
            run="r-depth", ok=False,
        )
        bad_ev = json.dumps(make_evidence("api", 1, ART_A, [{"id": "unit", "result": "fail", "ref": "r"}]))
        good_ev = json.dumps(make_evidence("api", 1, ART_A, [{"id": "unit", "result": "pass", "ref": "r"}]))
        self.v3(
            "verify", "api", "--attempt", "1", "--artifact", ART_A,
            "--evidence", bad_ev, "--evidence", good_ev,
            "--event-id", "e4-dup", "--expected-seq", "4",
            run="r-depth", ok=False,
        )

        # 4. F2-NEW-2: invalidate retracts only transitioned (changed) samples, keeping unchanged failed-exhausted sample
        chain = [
            {"id": "a", "role": "backend", "model": "demo-m1", "depends_on": [], "writes": ["src/a/"], "checks": ["u"]},
            {"id": "b", "role": "backend", "model": "demo-m2", "depends_on": ["a"], "writes": ["src/b/"], "checks": ["u"]},
        ]
        self.init_v3(chain, run="r-changed", config_path=self.settings)
        seq = 1
        self.v3("start", "a", "--reserve", "0.1", "--event-id", "s1", "--expected-seq", str(seq), run="r-changed"); seq += 1
        self.v3("bind", "a", "--attempt", "1", "--host-id", "h1", "--event-id", "b1", "--expected-seq", str(seq), run="r-changed"); seq += 1
        self.v3("complete", "a", "--attempt", "1", "--artifact", ART_A, "--actual", "0.05", "--event-id", "c1", "--expected-seq", str(seq), run="r-changed"); seq += 1
        ev_a = make_evidence("a", 1, ART_A, [{"id": "u", "result": "pass", "ref": "r1"}])
        self.v3("verify", "a", "--attempt", "1", "--artifact", ART_A, "--evidence", json.dumps(ev_a), "--event-id", "v1", "--expected-seq", str(seq), run="r-changed"); seq += 1
        # Exhaust retries on b
        for att in (1, 2):
            self.v3("start", "b", "--reserve", "0.1", "--event-id", f"sb{att}", "--expected-seq", str(seq), run="r-changed"); seq += 1
            self.v3("bind", "b", "--attempt", str(att), "--host-id", f"hb{att}", "--event-id", f"bb{att}", "--expected-seq", str(seq), run="r-changed"); seq += 1
            self.v3("fail", "b", "--attempt", str(att), "--actual", "0.05", "--event-id", f"fb{att}", "--expected-seq", str(seq), run="r-changed"); seq += 1
        self.assertEqual(self.cli("history", "collect", "r-changed", "--config", self.settings)["added"], 2)
        inv = self.v3("invalidate", "a", "--event-id", "inv1", "--expected-seq", str(seq), run="r-changed")
        self.assertEqual(inv["invalidated"], ["a", "b"])
        self.assertEqual(inv["changed"], ["a"])
        # Only a's sample retracted; b's unchanged exhausted-failure sample remains
        self.assertEqual([r["model"] for r in self.cli("history", "report")], ["demom2"])

    def test_final_recheck_byte_bounded_stdin_and_v2_stdin_and_cli_compat(self):
        """Final recheck F1/F2/F3: multibyte UTF-8 open-pipe byte limit on V3
        init/add/verify, full non-truncated V2 add stdin >2 MiB, and V2 CLI
        abbreviation/repeat tolerance isolated from V3 strict parsing."""
        limit = run_state.MAX_JSON_BYTES  # 2,097,152 bytes
        # 2,097,153 UTF-8 bytes with only 2,097,151 characters (1 three-byte char + ASCII)
        mb_over = "中".encode("utf-8") + (b" " * (limit + 1 - 3))
        self.assertEqual(len(mb_over), limit + 1)
        self.assertEqual(len(mb_over.decode("utf-8")), limit - 1)

        def assert_open_pipe_rejects_promptly(cmd_args):
            proc = subprocess.Popen(
                [sys.executable, "-B", str(S / "run_state.py"), *cmd_args],
                cwd=self.root,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=dict(os.environ, HOME=str(self.root)),
            )
            try:
                try:
                    proc.stdin.write(mb_over)
                    proc.stdin.flush()
                except BrokenPipeError:
                    pass
                # Leave stdin open to prove rejection does NOT wait for EOF
                rc = proc.wait(timeout=3)
                stderr = proc.stderr.read().decode("utf-8", errors="replace")
                self.assertNotEqual(rc, 0)
                self.assertNotIn("Traceback", stderr)
                self.assertIn("2 MiB", stderr)
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stdout.close()
                proc.stderr.close()

        # F1: multibyte UTF-8 >2 MiB rejected promptly on open pipe for init, add, verify
        assert_open_pipe_rejects_promptly(["init", "mb-init", "--runtime-v3", "--plan", "-"])

        self.init_v3(run="mb-v3")
        assert_open_pipe_rejects_promptly(
            ["add", "mb-v3", "--plan", "-", "--event-id", "e-mb-add", "--expected-seq", "1"]
        )
        self.v3("start", "api", "--event-id", "e1", "--expected-seq", "1", run="mb-v3")
        self.v3("bind", "api", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "2", run="mb-v3")
        self.v3("complete", "api", "--attempt", "1", "--artifact", ART_A, "--event-id", "e3", "--expected-seq", "3", run="mb-v3")
        assert_open_pipe_rejects_promptly(
            [
                "verify", "mb-v3", "api", "--attempt", "1", "--artifact", ART_A,
                "--evidence", "-", "--event-id", "e4", "--expected-seq", "4",
            ]
        )

        # Exact 2 MiB valid UTF-8 JSON on V3 init succeeds after EOF
        payload_bytes = json.dumps(self.plan).encode("utf-8")
        exact_2mib = (b" " * (limit - len(payload_bytes))) + payload_bytes
        self.assertEqual(len(exact_2mib), limit)
        proc_ok = subprocess.run(
            [sys.executable, "-B", str(S / "run_state.py"), "init", "mb-exact", "--runtime-v3", "--plan", "-"],
            cwd=self.root,
            input=exact_2mib,
            capture_output=True,
            env=dict(os.environ, HOME=str(self.root)),
        )
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr.decode("utf-8", errors="replace"))

        # F2: V2 add --plan - must NOT truncate >2 MiB valid or malformed inputs
        self.cli("run_state", "init", "v2-big", "--plan", '[{"id":"a"}]')
        v2_valid = (b" " * (limit + 10)) + b'[{"id":"b"}]'
        proc_v2_ok = subprocess.run(
            [sys.executable, "-B", str(S / "run_state.py"), "add", "v2-big", "--plan", "-"],
            cwd=self.root,
            input=v2_valid,
            capture_output=True,
            env=dict(os.environ, HOME=str(self.root)),
        )
        self.assertEqual(proc_v2_ok.returncode, 0, proc_v2_ok.stderr.decode("utf-8", errors="replace"))
        self.assertIn("b", json.loads(proc_v2_ok.stdout.decode("utf-8"))["statuses"])

        prefix = b'[{"id":"c"}]'
        v2_malformed = prefix + (b" " * (limit + 1 - len(prefix))) + b"not-json"
        proc_v2_bad = subprocess.run(
            [sys.executable, "-B", str(S / "run_state.py"), "add", "v2-big", "--plan", "-"],
            cwd=self.root,
            input=v2_malformed,
            capture_output=True,
            env=dict(os.environ, HOME=str(self.root)),
        )
        self.assertNotEqual(proc_v2_bad.returncode, 0)
        self.assertNotIn("c", self.cli("run_state", "resume", "v2-big")["statuses"])

        # F3: V2 keeps baseline abbreviation & repeated-flag tolerance while V3 stays strict
        v2_abbr = self.cli("run_state", "init", "v2-abbr", "--pl", '[{"id":"a"}]')
        self.assertEqual(list(v2_abbr["statuses"]), ["a"])
        v2_rep = self.cli("run_state", "init", "v2-rep", "--plan", '[{"id":"a"}]', "--plan", '[{"id":"b"}]')
        self.assertEqual(list(v2_rep["statuses"]), ["b"])
        # V3 still rejects abbreviated --runtime-v, --pl, and repeated --plan
        self.v3("init", "--runtime-v", "--plan", json.dumps(self.plan), run="v3-abbr1", ok=False)
        self.v3("init", "--runtime-v3", "--pl", json.dumps(self.plan), run="v3-abbr2", ok=False)
        self.v3("init", "--runtime-v3", "--plan", json.dumps(self.plan), "--plan", json.dumps(self.plan), run="v3-rep", ok=False)

    def test_v3_add_validates_order_and_history_excludes_stale(self):
        plan = [
            {"id": "api", "role": "backend", "model": "demo-m1", "difficulty": 4, "effort": "high",
             "depends_on": [], "writes": ["src/api/"], "checks": ["unit"]},
        ]
        self.init_v3(plan, config_path=self.settings)
        # Invalid V3 add (missing checks) fails
        self.v3(
            "add", "--plan", '[{"id":"bad","role":"backend","depends_on":[],"writes":[]}]',
            "--event-id", "a1", "--expected-seq", "1",
            ok=False,
        )
        # Valid V3 add succeeds
        added = self.v3(
            "add", "--plan", '[{"id":"docs","role":"implementation","model":"demo-m1","depends_on":[],"writes":["docs/"],"checks":["lint"]}]',
            "--event-id", "a2", "--expected-seq", "1",
        )
        self.assertEqual(added["seq"], 2)

        # Complete & verify api, then invalidate it -> history must NOT count invalidated api as success
        self.v3("start", "api", "--reserve", "0.2", "--event-id", "e1", "--expected-seq", "2")
        self.v3("bind", "api", "--attempt", "1", "--host-id", "h1", "--event-id", "e2", "--expected-seq", "3")
        self.v3("complete", "api", "--attempt", "1", "--artifact", ART_A, "--actual", "0.1", "--event-id", "e3", "--expected-seq", "4")
        ev1 = make_evidence("api", 1, ART_A, [{"id": "unit", "result": "pass", "ref": "r1"}])
        self.v3("verify", "api", "--attempt", "1", "--artifact", ART_A, "--evidence", json.dumps(ev1), "--event-id", "e4", "--expected-seq", "5")
        self.v3("invalidate", "api", "--event-id", "e5", "--expected-seq", "6")

        col1 = self.cli("history", "collect", "r3", "--config", self.settings)
        self.assertEqual(col1["added"], 0)
        self.assertEqual(self.cli("history", "report"), [])

        # Re-execute and re-verify api -> now history collects it with retries=1, first_pass=False
        self.v3("start", "api", "--reserve", "0.2", "--event-id", "e6", "--expected-seq", "7")
        self.v3("bind", "api", "--attempt", "2", "--host-id", "h2", "--event-id", "e7", "--expected-seq", "8")
        self.v3("complete", "api", "--attempt", "2", "--artifact", ART_B, "--actual", "0.15", "--event-id", "e8", "--expected-seq", "9")
        ev2 = make_evidence("api", 2, ART_B, [{"id": "unit", "result": "pass", "ref": "r2"}])
        self.v3("verify", "api", "--attempt", "2", "--artifact", ART_B, "--evidence", json.dumps(ev2), "--event-id", "e9", "--expected-seq", "10")

        col2 = self.cli("history", "collect", "r3", "--config", self.settings)
        self.assertEqual(col2["added"], 1)
        rep = self.cli("history", "report")
        self.assertEqual(len(rep), 1)
        self.assertEqual(rep[0]["pass_rate"], 1.0)
        self.assertEqual(rep[0]["first_pass_rate"], 0.0)
        self.assertEqual(rep[0]["avg_retries"], 1.0)


if __name__ == "__main__":
    unittest.main()
