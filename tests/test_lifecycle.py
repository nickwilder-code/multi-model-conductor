import json
from concurrent.futures import ThreadPoolExecutor
from test_p0 import Case


class Lifecycle(Case):
    def setUp(self):
        super().setUp()
        self.settings = self.root / "settings.json"
        self.settings.write_text(
            json.dumps({"budget": {"max_cost_usd": 2}, "history": {"enabled": True}})
        )

    def state(self, cmd, *args, ok=True):
        return self.cli("run_state", cmd, "demo", *args, ok=ok)

    def init(self, *tasks):
        self.state("init", "--config", self.settings, "--plan", json.dumps(list(tasks)))

    def test_limits(self):
        self.init({"id": "a"}, {"id": "b"})
        self.state("start", "a", ok=False)
        self.state("start", "a", "--reserve", "1.5")
        self.state("start", "b", "--reserve", "1.5", ok=False)
        self.state("complete", "a", "--actual", "0.5")
        self.state("start", "b", "--reserve", "1.5")
        self.assertEqual(self.state("resume")["reserved_usd"], 1.5)

    def test_parallel(self):
        self.init({"id": "a"}, {"id": "b"})

        def start(t):
            try:
                self.state("start", t, "--reserve", "1.5")
                return True
            except AssertionError:
                return False

        with ThreadPoolExecutor(2) as executor:
            self.assertEqual(sum(executor.map(start, ["a", "b"])), 1)
        self.assertEqual(self.state("resume")["reserved_usd"], 1.5)

    def test_recovery(self):
        self.init({"id": "a"}, {"id": "b", "depends_on": ["a"]})
        self.state("start", "a", "--reserve", "1")
        self.state("bind", "a", "--host-id", "h1")
        self.state("block", "a")
        self.assertEqual(self.state("resume")["reconcile"], ["a"])
        self.state("start", "a", "--reserve", "1", ok=False)
        self.state("unblock", "a")
        self.state("complete", "a", "--actual", "0.1")
        self.state("start", "b", "--reserve", "1", ok=False)
        self.state("verify", "a")
        self.assertEqual(self.state("resume")["ready"], ["b"])
        self.state("start", "a", "--reserve", "1", ok=False)

    def test_retry_and_unknown(self):
        self.init({"id": "a"})
        for _ in range(2):
            self.state("start", "a", "--reserve", "1")
            self.state("fail", "a")
        self.state("start", "a", "--reserve", "0", ok=False)
        report = self.state("resume")
        self.assertEqual(report["unknown_charges"], 2)
        self.assertEqual(report["remaining_usd"], 0)

    def test_cycle(self):
        self.state("init", "--plan", '[{"id":"a","depends_on":["a"]}]', ok=False)
        self.init({"id": "a"})
        self.state("init", "--plan", '[{"id":"a"}]', ok=False)

    def test_review_rounds(self):
        self.state("init", "--plan", '[{"id":"a","role":"review","round":3}]', ok=False)
        self.init({"id": "a", "role": "review", "round": 1})

    def test_history(self):
        self.init(
            {
                "id": "a",
                "model": "demo-v1",
                "role": "backend",
                "difficulty": 4,
                "effort": "high",
            }
        )
        self.state("start", "a", "--reserve", "1")
        self.state("complete", "a", "--actual", ".3")
        self.state("verify", "a")
        self.cli("history", "collect", "demo", ok=False)
        for _ in range(2):
            self.cli("history", "collect", "demo", "--config", self.settings)
        self.assertEqual(self.cli("history", "report")[0]["samples"], 1)
        self.assertEqual(self.cli("history", "reset", "--dry-run")["count"], 1)
        self.assertNotIn("depends_on", str(self.cli("history", "export")))
        self.cli("history", "reset", "--apply")
        self.assertEqual(self.cli("history", "report"), [])

    def test_review(self):
        caps = json.dumps(["gpt-1", "gpt-2", "claude-1", "gemini-1"])

        def panel(risk):
            return self.cli(
                "recommend",
                "--offline",
                "--role",
                "review",
                "--risk",
                risk,
                "--caps-json",
                caps,
            )["review"]

        self.assertEqual(panel("low")["required"], 0)
        self.assertEqual(panel("medium")["required"], 1)
        self.assertEqual(panel("high")["missing"], 2)

    def test_history_weights(self):
        from history import influence

        self.assertEqual(
            [influence(i) for i in [4, 5, 19, 20, 49, 50]],
            [0, 0.1, 0.1, 0.25, 0.25, 0.4],
        )

    def test_history_in_ranking(self):
        self.init(
            *[
                dict(id="t" + str(i), model="example", difficulty=3, effort="high")
                for i in range(5)
            ]
        )
        for i in range(5):
            self.state("start", "t" + str(i), "--reserve", "0")
            self.state("complete", "t" + str(i), "--actual", "0")
            self.state("verify", "t" + str(i))
        self.cli("history", "collect", "demo", "--config", self.settings)
        rows = [dict(model_name="example (high)", rating=80)]
        (self.cache / "arena_leaderboard.json").write_text(
            json.dumps({"boards": {"coding": rows}})
        )
        args = ["--offline", "--caps-json", '[{"model":"example","efforts":["high"]}]']
        baseline = self.cli("recommend", *args)["recommended"]
        result = self.cli("recommend", *args, "--config", self.settings)["recommended"]
        self.assertEqual(result["history"]["weight"], 0.1)
        self.assertGreater(result["score"], baseline["score"])
        self.assertNotIn("history", baseline)

    def test_distinct_reviewers(self):
        names = ["gpt-1", "gpt-2", "claude-1", "gemini-1"]
        rows = [
            dict(model_name=n, rating=50 if n == "weak" else 98 - i)
            for i, n in enumerate(names + ["weak"])
        ]
        (self.cache / "arena_leaderboard.json").write_text(
            json.dumps({"boards": {"coding": rows}})
        )
        r = self.cli(
            "recommend",
            "--offline",
            "--role",
            "review",
            "--risk",
            "high",
            "--author",
            "gpt-1",
            "--models",
            ",".join(names),
        )
        self.assertEqual([x["model"] for x in r["panel"]], ["gpt-2", "claude-1"])

    def test_cap_overrun_and_concurrency(self):
        self.settings.write_text(
            json.dumps({"budget": {"max_cost_usd": 2, "max_parallel_agents": 1}})
        )
        self.init({"id": "a"}, {"id": "b"})
        self.state("start", "a", "--reserve", ".2")
        self.state("start", "b", "--reserve", "0", ok=False)
        self.state("complete", "a", "--actual", ".4")
        self.state("start", "b", "--reserve", ".1", ok=False)

    def test_status_summary(self):
        self.init({"id": "a"})
        self.state("start", "a", "--reserve", "1")
        compact = self.state("resume", "--output", "compact")
        self.assertEqual(compact["statuses"], {"a": "running"})
        self.assertNotIn("tasks", compact)

    def test_settle_unknown(self):
        self.init({"id": "a"})
        self.state("start", "a", "--reserve", "1")
        self.state("fail", "a")
        self.state("settle", "a", "--attempt", "1", "--actual", ".1")
        self.assertEqual(self.state("resume")["remaining_usd"], 1.9)
        self.state("settle", "a", "--attempt", "1", "--actual", "0", ok=False)

    def test_review_critical(self):
        result = self.cli(
            "recommend",
            "--role",
            "review",
            "--models",
            "sample",
            "--offline",
            "--risk",
            "critical",
            "--difficulty",
            "1",
        )
        self.assertGreaterEqual(result["difficulty"], 4)
        self.assertTrue(result["review"]["special_tests"])

    def test_critical_minimum(self):
        self.settings.write_text(
            json.dumps({"review": {"strategy": "single", "max_reviewers": 1}})
        )
        r = self.cli(
            "recommend",
            "--config",
            self.settings,
            "--offline",
            "--models",
            "example",
            "--role",
            "review",
            "--risk",
            "critical",
        )
        self.assertEqual(r["review"]["required"], 2)
        self.assertEqual(r["review"]["missing"], 2)

    def test_failed_change_not_committed(self):
        self.state("init", "--plan", '[{"id":"a"}]')
        self.state("add", "--plan", '[{"id":"b","depends_on":["none"]}]', ok=False)
        self.assertEqual(self.state("resume")["ready"], ["a"])

    def test_model_missing_options(self):
        caps = {
            "providers": [
                dict(
                    providerInstanceId="demo", models=[dict(id="sample", options=None)]
                )
            ]
        }
        row = self.cli(
            "recommend",
            "--caps-json",
            json.dumps(caps),
            "--model",
            "sample",
            "--offline",
        )["recommended"]
        self.assertIsNone(row["effort"])

    def test_outcome_statistics(self):
        self.init({"id": "a", "role": "review", "model": "sample"})
        self.state("start", "a", "--reserve", "1")
        self.state("complete", "a", "--actual", "0.2")
        self.state("verify", "a", "--findings", "2", "--confirmed", "3", ok=False)
        self.state("verify", "a", "--findings", "4", "--confirmed", "3", "--major", "1")
        self.cli("history", "collect", "demo", "--config", self.settings)
        row = self.cli("history", "report")[0]
        self.assertEqual(row["confirmation_rate"], 0.75)
        self.assertEqual(row["confirmed_major"], 1)
