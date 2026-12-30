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

        # Re-dispatching a MUST fail
        self.v3("start", "a", "--reserve", "0.80", "--event-id", "e2", "--expected-seq", "2", ok=False)

        # Once bound, b can be proposed in parallel
        self.v3("bind", "a", "--attempt", "1", "--host-id", "h-a", "--event-id", "e3", "--expected-seq", "2")
        nxt_bound = self.v3("next")
        self.assertEqual(
            nxt_bound["actions"],
            [{"kind": "propose_start", "task": "b", "reason": "dependencies_verified"}],
        )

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

        # History MUST NOT collect stale api as verified success
        self.cli("history", "collect", "r3", "--config", self.settings)
        rep = self.cli("history", "report")
        # Only docs (model unknown skipped) -> let's test explicit model in dedicated history test too
        self.assertEqual(rep, [])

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
        self.assertFalse(init["subdelegation"]["authorized"])
        self.assertFalse(init["subdelegation"]["ledger_integrated"])
        self.assertIn("ledger", init["subdelegation"]["reason"])

        nxt = self.v3("next")
        self.assertFalse(nxt["subdelegation"]["authorized"])
        self.assertFalse(nxt["subdelegation"]["ledger_integrated"])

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
        self.v3("start", "a", "--event-id", "e1", "--expected-seq", "1")
        self.v3("bind", "a", "--attempt", "1", "--host-id", "ha", "--event-id", "e2", "--expected-seq", "2")
        # Conflicting b MUST fail while a is active
        self.v3("start", "b", "--event-id", "e3-b", "--expected-seq", "3", ok=False)
        # Non-overlapping src/ab/ succeeds in parallel
        self.v3("start", "c", "--event-id", "e3-c", "--expected-seq", "3")
        # Complete & verify a -> now b and serial dependent d can proceed (one at a time)
        self.v3("complete", "a", "--attempt", "1", "--artifact", ART_A, "--event-id", "e4", "--expected-seq", "4")
        ev_a = make_evidence("a", 1, ART_A, [{"id": "u", "result": "pass", "ref": "ref-a"}])
        self.v3("verify", "a", "--attempt", "1", "--artifact", ART_A, "--evidence", json.dumps(ev_a), "--event-id", "e5", "--expected-seq", "5")
        self.v3("start", "d", "--event-id", "e6", "--expected-seq", "6")
        self.v3("start", "b", "--event-id", "e7", "--expected-seq", "7", ok=False)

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
