import json
from test_p0 import Case


class Strategy(Case):
    def test_routes(self):
        cases = [
            ("direct", ["--turns", "3"]),
            ("explore_direct", ["--exploration", "high", "--difficulty", "2"]),
            ("plan_execute", ["--difficulty", "4"]),
            ("explore_plan_execute", ["--difficulty", "4", "--exploration", "high"]),
            (
                "parallel_execute",
                ["--work", "api:backend", "ui:frontend", "--isolated"],
            ),
            ("independent_review", ["--intent", "review"]),
        ]
        for expected, flags in cases:
            with self.subTest(expected=expected):
                result = self.cli("strategy", *flags)
                self.assertEqual(result["strategy"], expected)
                if expected == "independent_review":
                    self.assertEqual({t["role"] for t in result["tasks"]}, {"review"})

    def test_shared_contract_and_ledger(self):
        args = [
            "--work",
            "api:backend",
            "ui:frontend",
            "--isolated",
            "--exploration",
            "high",
            "--risk",
            "critical",
        ]
        tasks = self.cli("strategy", *args, "--ledger")
        state = self.cli("run_state", "init", "r", "--plan", json.dumps(tasks))
        self.assertEqual(state["ready"], ["explore"])
        self.assertEqual(state["tasks"]["ui"]["depends_on"], ["plan-review"])
        self.assertEqual(state["tasks"]["review-1"]["depends_on"], ["api", "ui"])
        self.assertIn("review-2", state["tasks"])

    def test_overlap_or_no_isolation(self):
        for flags in [[], ["--isolated", "--overlap", ".9"]]:
            r = self.cli("strategy", "--work", "api:backend", "ui:frontend", *flags)
            self.assertIn(
                "api", next(t for t in r["tasks"] if t["id"] == "ui")["depends_on"]
            )

    def test_ready_spec_and_user_override(self):
        result = self.cli(
            "strategy", "--readiness", "1", "--difficulty", "4", "--exploration", "high"
        )
        self.assertEqual(result["strategy"], "direct")
        self.cli(
            "strategy", "--intent", "review", "--strategy", "plan_execute", ok=False
        )
        self.cli(
            "strategy",
            "--strategy",
            "parallel_execute",
            "--work",
            "a:backend",
            "b:frontend",
            ok=False,
        )
        self.cli("strategy", "--overlap", "nan", ok=False)

    def test_explorer_route(self):
        result = self.cli(
            "recommend", "--role", "explorer", "--models", "demo", "--offline"
        )
        self.assertEqual(result["mode"], "economy")

    def test_subdelegation_config_validation(self):
        import common

        default_cfg = common.config()
        self.assertEqual(
            default_cfg["subdelegation"],
            {"enabled": True, "max_depth": 1, "max_subagents_per_task": 3},
        )
        good = self.root / "good.json"
        good.write_text(
            json.dumps(
                {"subdelegation": {"enabled": False, "max_depth": 0, "max_subagents_per_task": 1}}
            )
        )
        self.assertFalse(common.config(good)["subdelegation"]["enabled"])
        for bad_sd in [
            {"enabled": "yes"},
            {"max_depth": -1},
            {"max_depth": 4},
            {"max_subagents_per_task": 0},
            {"max_subagents_per_task": 11},
        ]:
            bad = self.root / "bad.json"
            bad.write_text(json.dumps({"subdelegation": bad_sd}))
            with self.assertRaises(ValueError):
                common.config(bad)

    def test_limits(self):
        cfg = self.root / "cfg.json"
        cfg.write_text('{"budget":{"max_total_tasks":1}}')
        self.cli(
            "strategy", "--risk", "critical", "--config", cfg, "--ledger", ok=False
        )


class Pack(Case):
    def setUp(self):
        super().setUp()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.src = self.repo / "service.py"
        self.src.write_text("def lookup():\n    return 2\n")
        (self.repo / "ui.py").write_text("def render(): pass")
        self.output = self.root / "pack.json"
        self.input = self.root / "spec.json"
        self.spec = dict(
            requirement="Find active users",
            contracts=["status is optional"],
            acceptance=["empty list returns 200"],
            anchors={
                "a": dict(
                    path="service.py", symbol="lookup", lines=[1, 2], purpose="query"
                ),
                "b": dict(
                    path="ui.py", symbol="render", lines=[1, 1], purpose="display"
                ),
            },
            tasks={},
        )
        for key, path, anchor in [("api", "service.py", "a"), ("ui", "ui.py", "b")]:
            self.spec["tasks"][key] = dict(
                goal="private-" + key,
                read=[anchor],
                writes=[path],
                decisions=["reuse existing interface"],
                non_goals=["no new dependencies"],
                steps=["add optional filter"],
                tests=[dict(command="python -m unittest", expect="pass")],
            )

    def build(self, ok=True):
        self.input.write_text(json.dumps(self.spec))
        return self.cli(
            "handoff",
            "build",
            "--repo",
            self.repo,
            "--input",
            self.input,
            "--output",
            self.output,
            ok=ok,
        )

    def read(self, key, ok=True):
        return self.cli(
            "handoff",
            "read",
            "--repo",
            self.repo,
            "--input",
            self.output,
            "--task",
            key,
            ok=ok,
        )

    def test_scoping_and_staleness(self):
        self.build()
        self.assertFalse(self.output.stat().st_mode & 0o077)
        self.assertNotIn("return 2", self.output.read_text())
        row = self.read("api")
        self.assertIn("private-api", str(row))
        self.assertNotIn("private-ui", str(row))
        self.assertNotIn("ui.py", str(row))
        self.src.write_text("def lookup(): return 3")
        self.read("api", ok=False)
        self.read("ui")
        review = self.cli("handoff", "review", "--input", self.output)
        self.assertEqual(set(review), {"requirement", "contracts", "acceptance"})

    def test_invalid_anchors(self):
        for item in [
            dict(symbol="unknown"),
            dict(lines=[1, 9]),
            dict(path="../spec.json"),
            dict(path=".env"),
        ]:
            old = self.spec["anchors"]["a"].copy()
            self.spec["anchors"]["a"].update(item)
            self.build(ok=False)
            self.spec["anchors"]["a"] = old

    def test_unsafe_or_missing_spec(self):
        task = self.spec["tasks"]["api"]
        for k, v in [
            ("non_goals", []),
            ("tests", [{"command": "true"}]),
            ("read", ["unknown"]),
            ("writes", ["../out"]),
        ]:
            old = task[k]
            task[k] = v
            self.build(ok=False)
            task[k] = old
        self.output = self.repo / "private.json"
        self.build(ok=False)

    def test_locator_and_no_overwrite(self):
        rows = self.cli(
            "handoff",
            "locate",
            "--repo",
            self.repo,
            "--term",
            "lookup",
            "--files",
            "service.py",
            "ui.py",
        )
        self.assertEqual(rows["matches"], [dict(path="service.py", lines=[1])])
        self.build()
        self.build(ok=False)

    def test_same_text_wrong_version(self):
        self.build()
        self.src.write_text("def lookup():\n    return 42\n")
        self.read("api", ok=False)

    def test_indirect_path(self):
        (self.repo / "alias.py").symlink_to(self.src)
        self.spec["anchors"]["a"]["path"] = "alias.py"
        self.build(ok=False)

    def test_changed_contract(self):
        self.build()
        pack = json.loads(self.output.read_text())
        pack["contracts"] = ["different contract"]
        self.output.write_text(json.dumps(pack))
        self.read("ui", ok=False)

    def test_explicit_mode(self):
        self.assertEqual(
            self.cli(
                "recommend",
                "--role",
                "explorer",
                "--mode",
                "auto",
                "--offline",
                "--models",
                "demo",
            )["mode"],
            "auto",
        )

    def test_parallel_parent_conflict(self):
        self.spec["tasks"]["api"]["writes"] = ["generated"]
        self.spec["tasks"]["ui"]["writes"] = ["generated/index.ts"]
        self.input.write_text(json.dumps(self.spec))
        self.cli(
            "handoff",
            "build",
            "--repo",
            self.repo,
            "--input",
            self.input,
            "--output",
            self.output,
            "--parallel",
            ok=False,
        )

    def test_parallel_write_conflict(self):
        self.spec["tasks"]["ui"]["writes"] = ["service.py"]
        self.input.write_text(json.dumps(self.spec))
        self.cli(
            "handoff",
            "build",
            "--repo",
            self.repo,
            "--input",
            self.input,
            "--output",
            self.output,
            "--parallel",
            ok=False,
        )
        self.spec["tasks"]["ui"]["writes"] = ["ui.py"]
        self.input.write_text(json.dumps(self.spec))
        self.cli(
            "handoff",
            "build",
            "--repo",
            self.repo,
            "--input",
            self.input,
            "--output",
            self.output,
            "--parallel",
        )

    def test_reuse_map_and_revision(self):
        p = self.cli(
            "strategy", "--difficulty", "4", "--exploration", "high", "--map-ready"
        )
        self.assertEqual(p["strategy"], "plan_execute")
        rev = self.build()["revision"]
        self.cli("run_state", "init", "resume-test", "--plan", '[{"id":"api"}]')
        self.cli("run_state", "start", "resume-test", "api", "--revision", rev)
        state = self.cli("run_state", "resume", "resume-test")
        self.assertEqual(state["tasks"]["api"]["revision"], rev)
        self.cli(
            "handoff",
            "read",
            "--repo",
            self.repo,
            "--input",
            self.output,
            "--task",
            "api",
            "--revision",
            "0" * 64,
            ok=False,
        )

    def test_read_warns_when_more_than_five_files(self):
        self.build()
        self.assertNotIn("warnings", self.read("api"))
        self.output.unlink()
        anchors = {}
        refs = []
        for i in range(6):
            name = f"mod_{i}.py"
            (self.repo / name).write_text(f"def fn_{i}():\n    return {i}\n")
            key = f"a{i}"
            anchors[key] = dict(
                path=name, symbol=f"fn_{i}", lines=[1, 2], purpose="core"
            )
            refs.append(key)
        self.spec["anchors"] = anchors
        self.spec["tasks"] = {
            "big": dict(
                goal="touch many",
                read=refs,
                writes=["mod_0.py"],
                decisions=["keep api"],
                non_goals=["no db"],
                steps=["edit"],
                tests=[dict(command="python -m unittest", expect="pass")],
            )
        }
        self.build()
        brief = self.read("big")
        self.assertIn("warnings", brief)
        self.assertIn("6 files", brief["warnings"][0])
