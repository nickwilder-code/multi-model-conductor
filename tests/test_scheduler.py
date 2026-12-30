from test_p0 import Case
from scheduler import propose

from copy import deepcopy
from unittest.mock import patch

from run_state import summary


def task(status="pending", *, depends_on=(), writes=(), attempts=()):
    return dict(
        status=status,
        role="implementation",
        depends_on=list(depends_on),
        writes=list(writes),
        attempts=list(attempts),
    )


def snapshot(tasks, **limit_overrides):
    limits = dict(
        max_parallel_agents=3,
        max_total_tasks=10,
        max_cost_usd=None,
        max_retries_per_task=1,
    )
    limits.update(limit_overrides)
    return summary(dict(seq=4, tasks=tasks, limits=limits))


def bound():
    return dict(host_id="host", reserve=None)


class Scheduler(Case):
    def test_completed_does_not_unlock_ui(self):
        snap = dict(seq=4, tasks={}, ready=[], reconcile=[],
                    awaiting_verification=["api"], unknown_charges=0,
                    remaining_usd=None, limits={"max_parallel_agents":3,
                    "max_total_tasks":10,"max_cost_usd":None})
        self.assertEqual(propose(snap)["actions"][0]["kind"], "verify")

    def actions(self, result):
        return [(action["kind"], action["task"]) for action in result["actions"]]

    def assert_failure(self, snap, reason_fragment):
        result = propose(snap)
        self.assertEqual(self.actions(result), [("report_failure", None)])
        action = result["actions"][0]
        reasons = " ".join([action["reason"], *action.get("details", [])])
        self.assertIn(reason_fragment, reasons)

    def test_full_summary_completed_dependency(self):
        snap = snapshot(dict(ui=task(depends_on=["api"]), api=task("completed")))
        snap["ready"] = ["ui"]
        result = propose(snap)
        self.assertEqual(result["ready"], [])
        self.assertEqual(self.actions(result), [("verify", "api")])

    def test_independent_ready_tasks_are_sorted_and_capped_by_slots(self):
        result = propose(
            snapshot(dict(c=task(), b=task(), a=task()), max_parallel_agents=2)
        )
        self.assertEqual(result["ready"], ["a", "b", "c"])
        self.assertEqual(result["slots"], 2)
        self.assertEqual(
            self.actions(result), [("propose_start", "a"), ("propose_start", "b")]
        )
        self.assertEqual(result["actions"][0]["reason"], "dependencies_verified")

    def test_minimal_snapshot_with_ready_ids(self):
        snap = snapshot({})
        snap["ready"] = ["b", "a"]
        self.assertEqual(
            self.actions(propose(snap)),
            [("propose_start", "a"), ("propose_start", "b")],
        )

    def test_bound_blocked_task_occupies_slot_and_can_resolve(self):
        snap = snapshot(
            dict(work=task(), blocked=task("blocked", attempts=[bound()])),
            max_parallel_agents=2,
        )
        result = propose(snap)
        self.assertEqual(result["slots"], 1)
        self.assertEqual(
            self.actions(result),
            [("resolve_block", "blocked"), ("propose_start", "work")],
        )

    def test_bound_running_task_occupies_slot_and_allows_parallel_work(self):
        snap = snapshot(
            dict(work=task(), running=task("running", attempts=[bound()])),
            max_parallel_agents=2,
        )
        snap["reconcile"] = []
        result = propose(snap)
        self.assertEqual(result["reconcile"], ["running"])
        self.assertEqual(result["slots"], 1)
        self.assertEqual(self.actions(result), [("propose_start", "work")])

    def test_unknown_host_suppresses_dispatch_but_allows_other_actions(self):
        active = {
            "a_empty_attempts": task("running"),
            "b_missing_host": task("running", attempts=[bound(), dict(reserve=None)]),
            "c_empty_host": task("blocked", attempts=[dict(reserve=None, host_id="")]),
            "d_unknown_attempt": task("running", attempts=[dict(bound(), host_state="unknown")]),
            "e_unknown_task": dict(task("running", attempts=[bound()]), host_state="unknown"),
        }
        snap = snapshot(
            dict(active, blocked=task("blocked", attempts=[bound()]),
                 completed=task("completed"), pending=task(), stale=task("stale")),
            max_parallel_agents=10,
        )
        snap["reconcile"].append("f_missing_task")
        result = propose(snap)
        unknown_ids = [*sorted(active), "f_missing_task"]
        self.assertEqual(result["reconcile"], sorted([*unknown_ids, "blocked"]))
        self.assertEqual(result["slots"], 3)
        self.assertEqual(
            self.actions(result),
            [("reconcile_unknown", name) for name in unknown_ids]
            + [("verify", "completed"), ("resolve_block", "blocked")],
        )

    def test_active_and_pairwise_write_conflicts_use_posix_segments(self):
        snap = snapshot(
            dict(
                running=task("running", writes=["SRC/A/"], attempts=[bound()]),
                a_exact=task(writes=["src/a"]),
                b_child=task(writes=["src/a/x.py"]),
                c_neighbor=task(writes=["src/ab/"]),
                d_pairwise=task(writes=["src/AB/sub/"]),
                e_read_only=task(),
                f_other=task(writes=["src/b.py"]),
            ),
            max_parallel_agents=4,
        )
        self.assertEqual(
            self.actions(propose(snap)),
            [("propose_start", name) for name in ("c_neighbor", "e_read_only", "f_other")],
        )

    def test_slot_limit_causes_wait_only_with_a_bound_running_task(self):
        snap = snapshot(
            dict(work=task(), running=task("running", attempts=[bound()])),
            max_parallel_agents=1,
        )
        result = propose(snap)
        self.assertEqual(result["slots"], 0)
        self.assertEqual(self.actions(result), [("wait", None)])

    def test_dispatch_limit_counts_all_attempts(self):
        tasks = dict(prior=task("verified", attempts=[bound(), bound()]),
                     work=task(), extra=task())
        self.assert_failure(snapshot(tasks, max_total_tasks=2), "dispatch")
        self.assertEqual(
            self.actions(propose(snapshot(tasks, max_total_tasks=3))),
            [("propose_start", "extra")],
        )

    def test_strict_budget_suppresses_dispatch_but_allows_verification(self):
        for overrun, remaining, reason in [
            (False, 0, "budget"),
            (False, -1, "budget"),
            (True, 5, "overrun"),
        ]:
            with self.subTest(overrun=overrun, remaining=remaining):
                tasks = dict(work=task(), stale=task("stale"))
                snap = snapshot(dict(tasks, completed=task("completed")), max_cost_usd=5)
                snap.update(overrun=overrun, remaining_usd=remaining)
                self.assertEqual(self.actions(propose(snap)), [("verify", "completed")])
                snap = snapshot(tasks, max_cost_usd=5)
                snap.update(overrun=overrun, remaining_usd=remaining)
                self.assert_failure(snap, reason)

    def test_overrun_only_stops_dispatch_under_strict_budget(self):
        snap = snapshot(dict(work=task()))
        snap["overrun"] = True
        self.assertEqual(self.actions(propose(snap)), [("propose_start", "work")])

    def test_unknown_charges_and_reserves_are_preserved(self):
        snap = snapshot(
            dict(finished=task("completed", attempts=[dict(reserve=1250000, actual=None)])),
            max_cost_usd=2,
        )
        result = propose(snap)
        self.assertEqual(result["seq"], 4)
        self.assertEqual(result["unknown_charges"], 1)
        self.assertEqual(result["unsettled_reserves_usd"], 1.25)
        self.assertEqual(result["remaining_usd"], 0.75)

    def test_reverify_has_priority_and_reserves_slots_dispatches_and_writes(self):
        tasks = dict(
            upstream=task("verified"),
            z_stale=task("stale", writes=["src/a/x.py"]),
            a_stale=task("stale", depends_on=["upstream"], writes=["src/a/"], attempts=[bound()]),
            b_conflict=task(writes=["src/a/other.py"]),
            c_downstream=task(depends_on=["a_stale"]),
            d_independent=task(),
            e_extra=task(),
            f_completed=task("completed"),
            g_blocked=task("blocked", attempts=[bound()]),
        )
        for limits in [
            dict(max_parallel_agents=3),
            dict(max_parallel_agents=5, max_total_tasks=4),
        ]:
            with self.subTest(limits=limits):
                snap = snapshot(tasks, **limits)
                snap["ready"].extend(["a_stale", "c_downstream", "f_completed"])
                snap["awaiting_verification"].append("a_stale")
                result = propose(snap)
                self.assertNotIn("a_stale", result["ready"])
                self.assertEqual(result["awaiting_verification"], ["f_completed"])
                self.assertEqual(
                    self.actions(result),
                    [
                        ("reverify", "a_stale"),
                        ("verify", "f_completed"),
                        ("resolve_block", "g_blocked"),
                        ("propose_start", "d_independent"),
                    ],
                )

    def test_stale_waits_for_verified_dependencies_and_active_write_scope(self):
        snap = snapshot(
            dict(
                upstream=task("completed"),
                dependent=task("stale", depends_on=["upstream"]),
                conflict=task("stale", writes=["src/a"]),
                active=task("blocked", writes=["src/a/"], attempts=[bound()]),
            )
        )
        self.assertEqual(
            self.actions(propose(snap)), [("verify", "upstream"), ("resolve_block", "active")]
        )

    def test_retry_exhaustion_for_stale_and_failed_tasks(self):
        for status in ("failed", "stale"):
            with self.subTest(status=status):
                snap = snapshot(dict(work=task(status, attempts=[bound(), bound()])))
                snap["ready"] = ["work"]
                self.assert_failure(snap, "retries")

    def test_cancelled_and_blocked_dependencies_report_failure(self):
        snap = snapshot(dict(a=task("cancelled"), b=task(depends_on=["a"])))
        snap["ready"] = ["a", "b"]
        self.assert_failure(snap, "cancelled")
        self.assert_failure(snapshot(dict(a=task("cancelled"))), "cancelled")

    def test_empty_and_deadlocked_tasks_report_failure(self):
        self.assert_failure(snapshot({}), "no_tasks")
        snap = snapshot(dict(a=task(depends_on=["b"]), b=task(depends_on=["a"])))
        self.assert_failure(snap, "dependencies")

    def test_done_requires_verified_tasks_and_empty_work_lists(self):
        snap = snapshot(dict(a=task("verified"), b=task("verified")))
        self.assertEqual(self.actions(propose(snap)), [("done", None)])
        for key in ("ready", "awaiting_verification", "reconcile"):
            with self.subTest(key=key):
                self.assertNotIn(("done", None), self.actions(propose(dict(snap, **{key: ["a"]}))))

    def test_deterministic_and_pure(self):
        snap = snapshot(dict(b=task(writes=["src/b"]), a=task(writes=["src/a"])))
        original = deepcopy(snap)
        error = AssertionError("scheduler attempted an external operation")
        with patch("sqlite3.connect", side_effect=error):
            with patch("socket.socket", side_effect=error):
                with patch("subprocess.Popen", side_effect=error):
                    first = propose(snap)
                    self.assertEqual(first, propose(snap))
        self.assertEqual(snap, original)
        first["ready"].clear()
        self.assertEqual(snap, original)

    def test_v3_verified_without_evidence_triggers_reconcile_unknown(self):
        import contracts

        art = "a" * 64
        valid_task = dict(
            task("verified", attempts=[dict(host_id="h1", reserve=0, actual=0, artifact=art)]),
            checks=["unit"],
        )
        valid_ver = contracts.validate_evidence(
            valid_task,
            1,
            art,
            {
                "task": "api",
                "attempt": 1,
                "artifact": art,
                "checks": [{"id": "unit", "result": "pass", "ref": "r1"}],
                "verifier": "rev-1",
            },
            task_id="api",
        )
        valid_task["attempts"][-1]["verification"] = valid_ver

        # Valid V3 verification reaches done
        snap_ok = snapshot(dict(api=deepcopy(valid_task)))
        snap_ok["schema_version"] = 3
        self.assertEqual(self.actions(propose(snap_ok)), [("done", None)])

        # Corrupted stored verification variants must NEVER return done or unlock ui
        mutations = [
            ("missing_verification", lambda t: t["attempts"][-1].pop("verification")),
            ("bad_digest", lambda t: t["attempts"][-1]["verification"].update(evidence_digest="0" * 64)),
            ("extra_field", lambda t: t["attempts"][-1]["verification"].update(extra="x")),
            ("unhashable_check_id", lambda t: t["attempts"][-1]["verification"]["checks"][0].update(id=[])),
            ("non_hex_artifact", lambda t: (t["attempts"][-1].update(artifact="z" * 64), t["attempts"][-1]["verification"].update(artifact="z" * 64))),
        ]
        for name, mutate in mutations:
            with self.subTest(mutation=name):
                bad_api = deepcopy(valid_task)
                mutate(bad_api)
                snap = snapshot(dict(api=bad_api, ui=task(depends_on=["api"])))
                snap["schema_version"] = 3
                result = propose(snap)
                self.assertEqual(
                    result["actions"],
                    [{"kind": "reconcile_unknown", "task": "api", "reason": "verified_without_valid_evidence"}],
                )
                self.assertEqual(result["ready"], [])

    def test_wait_surfaces_strict_budget_exhaustion_details(self):
        snap = snapshot(
            dict(
                running=task("running", attempts=[dict(host_id="h1", reserve=2000000)]),
                pending=task(),
            ),
            max_cost_usd=2,
        )
        result = propose(snap)
        self.assertEqual(
            result["actions"],
            [
                {
                    "kind": "wait",
                    "task": None,
                    "reason": "running_tasks_in_flight",
                    "details": ["strict_budget_exhausted"],
                }
            ],
        )
