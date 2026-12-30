"""Tests for Runtime V3 contracts module (scripts/contracts.py)."""

import copy
import hashlib
import json
import math
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_p0 import Case  # noqa: E402

try:
    import contracts  # noqa: E402
except ImportError as exc:  # pragma: no cover - red phase proof
    contracts = None
    IMPORT_ERROR = exc
else:
    IMPORT_ERROR = None

FIX = Path(__file__).resolve().parent / "fixtures" / "v3"
A64 = "a" * 64


def canonical_bytes(obj):
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("utf-8")


def canonical_digest(obj):
    return hashlib.sha256(canonical_bytes(obj)).hexdigest()


def sha_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class ContractsCase(Case):
    def setUp(self):
        super().setUp()
        if contracts is None:
            self.fail("scripts/contracts.py missing: %r" % (IMPORT_ERROR,))


# ---------------------------------------------------------------------------
# validate_order
# ---------------------------------------------------------------------------


class ValidateOrderTests(ContractsCase):
    def order(self, **overrides):
        base = {
            "id": "api",
            "role": "backend",
            "depends_on": [],
            "writes": ["src/api/"],
            "checks": ["unit"],
        }
        base.update(overrides)
        return base

    def assertInvalid(self, order):
        with self.assertRaises(ValueError):
            contracts.validate_order(order)

    def test_fixture_plan_orders_are_valid(self):
        plan = json.loads((FIX / "plan.json").read_text())
        self.assertEqual(len(plan), 2)
        for raw in plan:
            out = contracts.validate_order(raw)
            self.assertEqual(
                list(out.keys()),
                [
                    "id",
                    "role",
                    "depends_on",
                    "writes",
                    "checks",
                    "difficulty",
                    "round",
                    "model",
                    "effort",
                ],
            )
            self.assertEqual(out["id"], raw["id"])
            self.assertEqual(out["role"], raw["role"])
            self.assertEqual(out["depends_on"], raw["depends_on"])
            self.assertEqual(out["writes"], raw["writes"])
            self.assertEqual(out["checks"], raw["checks"])

        self.assertEqual(
            contracts.validate_order(plan[0]),
            {
                "id": "api",
                "role": "backend",
                "depends_on": [],
                "writes": ["src/api/"],
                "checks": ["unit"],
                "difficulty": 3,
                "round": 1,
                "model": "unknown",
                "effort": "default",
            },
        )

    def test_optional_fields_preserved_and_read_only_writes(self):
        out = contracts.validate_order(
            self.order(
                difficulty=4.5,
                round=3,
                model="gpt-x",
                effort="high",
                writes=[],
                depends_on=["base", "lint_1", "e2e.ui"],
                checks=["unit", "lint"],
            )
        )
        self.assertEqual(out["difficulty"], 4.5)
        self.assertIs(type(out["difficulty"]), float)
        self.assertEqual(out["round"], 3)
        self.assertEqual(out["model"], "gpt-x")
        self.assertEqual(out["effort"], "high")
        self.assertEqual(out["writes"], [])
        self.assertEqual(out["depends_on"], ["base", "lint_1", "e2e.ui"])
        self.assertEqual(out["checks"], ["unit", "lint"])

    def test_integer_difficulty_default_is_int(self):
        out = contracts.validate_order(self.order())
        self.assertIs(type(out["difficulty"]), int)
        self.assertEqual(out["difficulty"], 3)
        self.assertIs(type(out["round"]), int)

    def test_returns_new_lists(self):
        raw = self.order(depends_on=["base"], checks=["unit", "lint"])
        raw["writes"] = ["src/api/"]
        raw_checks = list(raw["checks"])
        raw_deps = list(raw["depends_on"])
        raw_writes = list(raw["writes"])
        out = contracts.validate_order(raw)
        out["writes"].append("src/ui/")
        out["checks"].append("e2e")
        out["depends_on"].append("other")
        self.assertEqual(raw["writes"], raw_writes)
        self.assertEqual(raw["checks"], raw_checks)
        self.assertEqual(raw["depends_on"], raw_deps)

    def test_non_dict_rejected(self):
        for bad in [[], "api", None, 3, ["api"]]:
            self.assertInvalid(bad)

    def test_missing_required_fields(self):
        for key in ["id", "role", "depends_on", "writes", "checks"]:
            with self.subTest(key=key):
                raw = self.order()
                del raw[key]
                self.assertInvalid(raw)

    def test_unknown_fields_rejected(self):
        for key, value in [
            ("status", "pending"),
            ("attempts", []),
            ("priority", 1),
            ("notes", "x"),
            ("artifact", A64),
            ("owner", "me"),
        ]:
            with self.subTest(key=key):
                self.assertInvalid(self.order(**{key: value}))

    def test_id_validation(self):
        for good in ["a", "0", "-lead", "_ok", "A-b_c.d", "x" * 128]:
            with self.subTest(good=good):
                self.assertEqual(contracts.validate_order(self.order(id=good))["id"], good)
        for bad in ["", " ", "a b", "a/b", ".lead", "a\n", "é", "x" * 129, 5, None, ["a"]]:
            with self.subTest(bad=bad):
                self.assertInvalid(self.order(id=bad))

    def test_role_model_effort_validation(self):
        for field in ["role", "model", "effort"]:
            with self.subTest(field=field, good=True):
                out = contracts.validate_order(self.order(**{field: "ok_id-1.2"}))
                self.assertEqual(out[field], "ok_id-1.2")
            for bad in ["", " ", "a b", "a/b", ".x", "x" * 129, 5, None]:
                with self.subTest(field=field, bad=bad):
                    self.assertInvalid(self.order(**{field: bad}))

    def test_depends_on_validation(self):
        self.assertEqual(contracts.validate_order(self.order(depends_on=[]))["depends_on"], [])
        self.assertEqual(
            contracts.validate_order(self.order(depends_on=["a", "b_1", "c.d"]))["depends_on"],
            ["a", "b_1", "c.d"],
        )
        for bad in [
            "api",
            {"api": True},
            ["api", "api"],
            ["api", " api"],
            ["api/x"],
            [1],
            [None],
            None,
        ]:
            with self.subTest(bad=bad):
                self.assertInvalid(self.order(depends_on=bad))

    def test_checks_validation(self):
        self.assertEqual(
            contracts.validate_order(self.order(checks=["unit", "lint-1", "e2e.ui"]))["checks"],
            ["unit", "lint-1", "e2e.ui"],
        )
        for bad in [
            [],
            ["unit", "unit"],
            "unit",
            {"unit": True},
            [""],
            ["a/b"],
            ["a b"],
            ["unit", 2],
            [None],
            None,
        ]:
            with self.subTest(bad=bad):
                self.assertInvalid(self.order(checks=bad))

    def test_difficulty_validation(self):
        for good in [1, 5, 2.5, 1.0, 5.0, 3, 4]:
            with self.subTest(good=good):
                out = contracts.validate_order(self.order(difficulty=good))
                self.assertEqual(out["difficulty"], good)
        for bad in [0, 0.999, 5.001, 6, -1, True, False, float("nan"), float("inf"), float("-inf"), "3", None, [3]]:
            with self.subTest(bad=bad):
                self.assertInvalid(self.order(difficulty=bad))

    def test_round_validation(self):
        for good in [1, 2, 10]:
            with self.subTest(good=good):
                self.assertEqual(contracts.validate_order(self.order(round=good))["round"], good)
        for bad in [0, -1, True, False, 1.5, 2.0, "1", None]:
            with self.subTest(bad=bad):
                self.assertInvalid(self.order(round=bad))

    def test_writes_container_validation(self):
        for bad in ["src/a/", {"src/a/": 1}, None, 5, ("src/a/",)]:
            with self.subTest(bad=bad):
                self.assertInvalid(self.order(writes=bad))

    def test_writes_valid_entries(self):
        good_writes = [
            "src/api/",
            "README.md",
            "docs/a/b.txt",
            "a b/c d.txt",
            "café/menu.md",
            ".gitignore",
            "src/.github/workflows/ci.yml",
            "src/a..b/",
            "a/...",
            "src/_x/",
        ]
        out = contracts.validate_order(self.order(writes=good_writes))
        self.assertEqual(out["writes"], good_writes)
        self.assertEqual(contracts.validate_order(self.order(writes=[]))["writes"], [])

    def test_writes_invalid_entries(self):
        bad_paths = [
            "",
            " ",
            "  ",
            "/abs/path",
            "/",
            "src/a ",
            " src/a",
            "src/a\n",
            "a\tb",
            "src/\0x",
            "src/a\x7fb",
            "src\\a.py",
            "src\\a\\b/",
            "C:/x",
            "C:x",
            "c:foo",
            "C:\\x",
            "src//a",
            "src/a//",
            "src//",
            "//server/share",
            "src/./a",
            "src/../a",
            ".",
            "..",
            "./a",
            "a/.",
            "a/..",
            ".git",
            ".git/",
            ".git/config",
            "src/.git",
            "src/.Git/hooks/",
            ".GIT/x",
            "src/.git/HEAD",
            "a/../b",
        ]
        for bad in bad_paths:
            with self.subTest(bad=bad):
                self.assertInvalid(self.order(writes=[bad]))
        for bad_entry in [1, None, ["a"], {"a": 1}, b"src/a"]:
            with self.subTest(entry=bad_entry):
                self.assertInvalid(self.order(writes=[bad_entry]))

    def test_writes_duplicates_rejected(self):
        for dup in [
            ["src/a", "src/a"],
            ["src/a/", "src/a/"],
            ["README.md", "README.md"],
            ["src/a/", "README.md", "src/a/"],
        ]:
            with self.subTest(dup=dup):
                self.assertInvalid(self.order(writes=dup))


# ---------------------------------------------------------------------------
# writes_conflict / find_write_conflicts
# ---------------------------------------------------------------------------


class WriteConflictTests(ContractsCase):
    def test_conflict_matrix(self):
        cases = [
            (["src/a/"], ["src/a/x.py"], True),
            (["src/a/"], ["src/a/sub/"], True),
            (["src/a/"], ["src/a/sub/x.py"], True),
            (["src/a"], ["src/a/"], True),
            (["src/a/"], ["src/a"], True),
            (["src/a.py"], ["src/a.py"], True),
            (["src/a.py"], ["src/a.py/"], True),
            (["src/a/"], ["src/ab/"], False),
            (["src/a/"], ["src/ab/x.py"], False),
            (["src/a.py"], ["src/a.pyc"], False),
            (["src/a/b.py"], ["src/a/c.py"], False),
            (["src/A/"], ["src/a/x.py"], True),
            (["src/API.py"], ["src/api.py"], True),
            (["src/a/b"], ["src/a/B"], True),
            ([], ["src/a/"], False),
            (["src/a/"], [], False),
            ([], [], False),
            (["src/a/", "docs/"], ["src/a/x.py"], True),
            (["docs/", "src/b/"], ["src/a/x.py"], False),
            (["src/b/", "src/a/"], ["docs/"], False),
        ]
        for a, b, expected in cases:
            with self.subTest(a=a, b=b):
                self.assertIs(contracts.writes_conflict(a, b), expected)
                self.assertIs(contracts.writes_conflict(b, a), expected)

    def test_validation(self):
        for a, b in [
            ("src/a/", []),
            ([], "src/a/"),
            (None, []),
            ([1], []),
            (["src/a/"], ["/abs"]),
            (["src/a/"], ["../x"]),
            (["src/a/"], ["src\\a"]),
            (["src/a/"], [".git"]),
            (["src/a/"], [""]),
        ]:
            with self.subTest(a=a, b=b):
                with self.assertRaises(ValueError):
                    contracts.writes_conflict(a, b)

    def test_find_write_conflicts_pairwise(self):
        task_writes = {
            "ui": ["src/ui/", "src/api/ui.py"],
            "api": ["src/api/"],
            "docs": ["docs/"],
            "ro": [],
            "shared": ["src/api/"],
            "review": ["src/api/", "src/ui/"],
        }
        self.assertEqual(
            contracts.find_write_conflicts(task_writes),
            [
                ("api", "review"),
                ("api", "shared"),
                ("api", "ui"),
                ("review", "shared"),
                ("review", "ui"),
                ("shared", "ui"),
            ],
        )

    def test_find_write_conflicts_none(self):
        task_writes = {
            "api": ["src/api/"],
            "ui": ["src/ui/"],
            "docs": ["docs/"],
            "ro": [],
        }
        self.assertEqual(contracts.find_write_conflicts(task_writes), [])
        self.assertEqual(contracts.find_write_conflicts({}), [])
        self.assertEqual(contracts.find_write_conflicts({"a": []}), [])

    def test_find_write_conflicts_validation(self):
        for bad in [[], None, "x", {"a": "src/a/"}, {"a": [1]}, {1: ["a"]}]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    contracts.find_write_conflicts(bad)


# ---------------------------------------------------------------------------
# validate_evidence
# ---------------------------------------------------------------------------


class EvidenceTests(ContractsCase):
    def setUp(self):
        super().setUp()
        self.fixture = json.loads((FIX / "evidence_valid.json").read_text())

    def task(self, **overrides):
        task = {
            "id": "api",
            "role": "backend",
            "depends_on": [],
            "writes": ["src/api/"],
            "checks": ["unit"],
            "status": "completed",
            "attempts": [
                {
                    "reserve": 1000000,
                    "started": 1700000000.0,
                    "artifact": A64,
                    "outcome": "complete",
                }
            ],
        }
        task.update(overrides)
        return task

    def assertInvalid(self, task, attempt_no, artifact, evidence, **kwargs):
        with self.assertRaises(ValueError):
            contracts.validate_evidence(task, attempt_no, artifact, evidence, **kwargs)

    def test_valid_four_arg_call_uses_task_id(self):
        result = contracts.validate_evidence(
            self.task(), 1, A64, copy.deepcopy(self.fixture)
        )
        self.assertEqual(
            set(result),
            {"task", "attempt", "artifact", "verifier", "checks", "evidence_digest"},
        )
        self.assertEqual(result["task"], "api")
        self.assertEqual(result["attempt"], 1)
        self.assertEqual(result["artifact"], A64)
        self.assertEqual(result["verifier"], "reviewer-1")
        self.assertEqual(
            result["checks"], [{"id": "unit", "result": "pass", "ref": "test-run-17"}]
        )
        self.assertRegex(result["evidence_digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(
            result["evidence_digest"],
            canonical_digest(
                {
                    "task": "api",
                    "attempt": 1,
                    "artifact": A64,
                    "checks": [{"id": "unit", "result": "pass", "ref": "test-run-17"}],
                    "verifier": "reviewer-1",
                }
            ),
        )
        for check in result["checks"]:
            self.assertEqual(set(check), {"id", "result", "ref"})

    def test_keyword_task_id_without_embedded_id(self):
        task = self.task()
        del task["id"]
        result = contracts.validate_evidence(
            task, 1, A64, copy.deepcopy(self.fixture), task_id="api"
        )
        self.assertEqual(result["task"], "api")

    def test_embedded_and_keyword_must_match(self):
        result = contracts.validate_evidence(
            self.task(), 1, A64, copy.deepcopy(self.fixture), task_id="api"
        )
        self.assertEqual(result["task"], "api")
        self.assertInvalid(
            self.task(), 1, A64, copy.deepcopy(self.fixture), task_id="ui"
        )

    def test_missing_task_id_raises(self):
        task = self.task()
        del task["id"]
        self.assertInvalid(task, 1, A64, copy.deepcopy(self.fixture))

    def test_invalid_task_id_raises(self):
        self.assertInvalid(
            self.task(id="bad id"), 1, A64, copy.deepcopy(self.fixture)
        )
        self.assertInvalid(
            self.task(id=None), 1, A64, copy.deepcopy(self.fixture), task_id="api"
        )
        self.assertInvalid(
            self.task(), 1, A64, copy.deepcopy(self.fixture), task_id="bad id"
        )
        self.assertInvalid(
            self.task(), 1, A64, copy.deepcopy(self.fixture), task_id=5
        )

    def test_task_must_be_dict(self):
        for bad in [[], None, "api", 5]:
            with self.subTest(bad=bad):
                self.assertInvalid(bad, 1, A64, copy.deepcopy(self.fixture))

    def test_attempts_shape(self):
        self.assertInvalid(
            self.task(attempts="x"), 1, A64, copy.deepcopy(self.fixture)
        )
        task = self.task()
        del task["attempts"]
        self.assertInvalid(task, 1, A64, copy.deepcopy(self.fixture))
        self.assertInvalid(
            self.task(attempts=["bad"]), 1, A64, copy.deepcopy(self.fixture)
        )

    def test_wrong_evidence_task(self):
        ev = copy.deepcopy(self.fixture)
        ev["task"] = "ui"
        self.assertInvalid(self.task(), 1, A64, ev)
        ev = copy.deepcopy(self.fixture)
        ev["task"] = None
        self.assertInvalid(self.task(), 1, A64, ev)

    def test_attempt_validation(self):
        for attempt_no in [0, 2, -1, True, False, 1.0, "1", None]:
            with self.subTest(attempt_no=attempt_no):
                self.assertInvalid(
                    self.task(), attempt_no, A64, copy.deepcopy(self.fixture)
                )
        # evidence attempt mismatch
        for ev_attempt in [2, 0, True, "1", 1.0, None]:
            with self.subTest(ev_attempt=ev_attempt):
                ev = copy.deepcopy(self.fixture)
                ev["attempt"] = ev_attempt
                self.assertInvalid(self.task(), 1, A64, ev)

    def test_second_attempt(self):
        task = self.task()
        task["attempts"].append({"artifact": "b" * 64, "outcome": "complete"})
        ev = copy.deepcopy(self.fixture)
        ev["attempt"] = 2
        ev["artifact"] = "b" * 64
        result = contracts.validate_evidence(task, 2, "b" * 64, ev)
        self.assertEqual(result["attempt"], 2)
        self.assertEqual(result["artifact"], "b" * 64)
        # attempt 1 evidence against a 2-attempt task still works for attempt 1
        first = contracts.validate_evidence(task, 1, A64, copy.deepcopy(self.fixture))
        self.assertEqual(first["attempt"], 1)
        self.assertNotEqual(first["evidence_digest"], result["evidence_digest"])

    def test_recorded_artifact_missing_or_invalid(self):
        cases = []
        missing = self.task()
        del missing["attempts"][0]["artifact"]
        cases.append(missing)
        for bad in [None, "", "A" * 64, "a" * 63, "a" * 65, "g" * 64, 5, "a" * 63 + "\n"]:
            cases.append(self.task(attempts=[{"artifact": bad}]))
        for idx, task in enumerate(cases):
            with self.subTest(idx=idx):
                self.assertInvalid(task, 1, A64, copy.deepcopy(self.fixture))

    def test_recomputed_artifact_validation(self):
        for bad in ["b" * 64, None, "A" * 64, "a" * 63, "a" * 65, 5, ""]:
            with self.subTest(bad=bad):
                self.assertInvalid(
                    self.task(), 1, bad, copy.deepcopy(self.fixture)
                )

    def test_evidence_artifact_validation(self):
        for bad in ["c" * 64, "A" * 64, None, 5, "a" * 63, "a" * 65, ""]:
            with self.subTest(bad=bad):
                ev = copy.deepcopy(self.fixture)
                ev["artifact"] = bad
                self.assertInvalid(self.task(), 1, A64, ev)

    def test_check_coverage(self):
        task = self.task(checks=["unit", "lint"])
        # missing lint
        self.assertInvalid(task, 1, A64, copy.deepcopy(self.fixture))
        # duplicate unit
        ev = copy.deepcopy(self.fixture)
        ev["checks"].append({"id": "unit", "result": "pass", "ref": "other"})
        self.assertInvalid(task, 1, A64, ev)
        # unknown check with both required
        ev = copy.deepcopy(self.fixture)
        ev["checks"].append({"id": "lint", "result": "pass", "ref": "lint-run-1"})
        ev["checks"].append({"id": "e2e", "result": "pass", "ref": "e2e-1"})
        self.assertInvalid(task, 1, A64, ev)
        # empty evidence checks
        ev = copy.deepcopy(self.fixture)
        ev["checks"] = []
        self.assertInvalid(task, 1, A64, ev)
        # non-list checks
        ev = copy.deepcopy(self.fixture)
        ev["checks"] = {"unit": "pass"}
        self.assertInvalid(task, 1, A64, ev)
        # empty/missing task checks
        self.assertInvalid(self.task(checks=[]), 1, A64, copy.deepcopy(self.fixture))
        task_no_checks = self.task()
        del task_no_checks["checks"]
        self.assertInvalid(task_no_checks, 1, A64, copy.deepcopy(self.fixture))
        # valid two-check evidence
        ev = copy.deepcopy(self.fixture)
        ev["checks"].append({"id": "lint", "result": "pass", "ref": "lint-run-1"})
        out = contracts.validate_evidence(task, 1, A64, ev)
        self.assertEqual([c["id"] for c in out["checks"]], ["lint", "unit"])

    def test_check_item_shape(self):
        for item in [
            "unit",
            None,
            {"id": "unit", "result": "pass"},
            {"id": "unit", "result": "pass", "ref": "r", "command": "pytest"},
            {"result": "pass", "ref": "r"},
            {"id": "unit", "ref": "r"},
            {"id": "unit", "result": "pass", "ref": None},
        ]:
            with self.subTest(item=item):
                ev = copy.deepcopy(self.fixture)
                ev["checks"] = [item]
                self.assertInvalid(self.task(), 1, A64, ev)

    def test_check_result_must_be_pass(self):
        for result in ["fail", "inconclusive", "PASS", "Pass", "", None, True, 1]:
            with self.subTest(result=result):
                ev = copy.deepcopy(self.fixture)
                ev["checks"][0]["result"] = result
                self.assertInvalid(self.task(), 1, A64, ev)

    def test_check_ref_validation(self):
        for bad in [
            "",
            "   ",
            "\t",
            "a\nb",
            "a\rb",
            "a\0b",
            "a\tb",
            "line ends\n",
            17,
            None,
            "x" * 257,
            ["ref"],
        ]:
            with self.subTest(bad=bad):
                ev = copy.deepcopy(self.fixture)
                ev["checks"][0]["ref"] = bad
                self.assertInvalid(self.task(), 1, A64, ev)
        for good in ["x", "x" * 256, "logs/2026-01-01.txt line 42", "verified ok"]:
            with self.subTest(good=good):
                ev = copy.deepcopy(self.fixture)
                ev["checks"][0]["ref"] = good
                out = contracts.validate_evidence(self.task(), 1, A64, ev)
                self.assertEqual(out["checks"][0]["ref"], good)

    def test_top_level_evidence_shape(self):
        for bad in [[], None, "evidence", 5]:
            with self.subTest(bad=bad):
                self.assertInvalid(self.task(), 1, A64, bad)
        for key in ["task", "attempt", "artifact", "checks", "verifier"]:
            with self.subTest(missing=key):
                ev = copy.deepcopy(self.fixture)
                del ev[key]
                self.assertInvalid(self.task(), 1, A64, ev)
        for key, value in [
            ("notes", "extra"),
            ("command", "pytest -q"),
            ("logs", []),
            ("evidence_digest", A64),
            ("stale", False),
        ]:
            with self.subTest(extra=key):
                ev = copy.deepcopy(self.fixture)
                ev[key] = value
                self.assertInvalid(self.task(), 1, A64, ev)

    def test_verifier_validation(self):
        for good in ["reviewer-1", "bot_2", "r.x", "x" * 128]:
            with self.subTest(good=good):
                ev = copy.deepcopy(self.fixture)
                ev["verifier"] = good
                self.assertEqual(
                    contracts.validate_evidence(self.task(), 1, A64, ev)["verifier"],
                    good,
                )
        for bad in ["", " ", "has space", "a/b", "a\n", 5, None, "x" * 129, ".lead"]:
            with self.subTest(bad=bad):
                ev = copy.deepcopy(self.fixture)
                ev["verifier"] = bad
                self.assertInvalid(self.task(), 1, A64, ev)

    def test_checks_sorted_and_order_independent(self):
        task = self.task(checks=["unit", "lint", "e2e"])
        items_ab = [
            {"id": "unit", "result": "pass", "ref": "r1"},
            {"id": "lint", "result": "pass", "ref": "r2"},
            {"id": "e2e", "result": "pass", "ref": "r3"},
        ]
        items_ba = [
            {"id": "e2e", "result": "pass", "ref": "r3"},
            {"id": "lint", "result": "pass", "ref": "r2"},
            {"id": "unit", "result": "pass", "ref": "r1"},
        ]
        ev_a = copy.deepcopy(self.fixture)
        ev_a["checks"] = items_ab
        ev_b = copy.deepcopy(self.fixture)
        ev_b["checks"] = items_ba
        out_a = contracts.validate_evidence(task, 1, A64, ev_a)
        out_b = contracts.validate_evidence(task, 1, A64, ev_b)
        self.assertEqual([c["id"] for c in out_a["checks"]], ["e2e", "lint", "unit"])
        self.assertEqual(out_a, out_b)

    def test_digest_changes_with_content(self):
        base = contracts.validate_evidence(self.task(), 1, A64, copy.deepcopy(self.fixture))
        variants = []
        ev = copy.deepcopy(self.fixture)
        ev["verifier"] = "reviewer-2"
        variants.append(contracts.validate_evidence(self.task(), 1, A64, ev))
        ev = copy.deepcopy(self.fixture)
        ev["checks"][0]["ref"] = "test-run-18"
        variants.append(contracts.validate_evidence(self.task(), 1, A64, ev))
        task2 = self.task(attempts=[{"artifact": "b" * 64}])
        ev = copy.deepcopy(self.fixture)
        ev["artifact"] = "b" * 64
        variants.append(contracts.validate_evidence(task2, 1, "b" * 64, ev))
        task3 = self.task(id="ui")
        ev = copy.deepcopy(self.fixture)
        ev["task"] = "ui"
        variants.append(contracts.validate_evidence(task3, 1, A64, ev))
        for other in variants:
            self.assertNotEqual(base["evidence_digest"], other["evidence_digest"])
        self.assertEqual(
            len({v["evidence_digest"] for v in variants}), len(variants)
        )

    def test_inputs_not_mutated(self):
        task = self.task()
        ev = copy.deepcopy(self.fixture)
        ev["checks"].append({"id": "unit", "result": "pass", "ref": "second"})
        # duplicate makes it invalid, so use valid multi-check task instead
        task = self.task(checks=["unit", "lint"])
        ev = copy.deepcopy(self.fixture)
        ev["checks"].append({"id": "lint", "result": "pass", "ref": "lint-1"})
        task_before = copy.deepcopy(task)
        ev_before = copy.deepcopy(ev)
        contracts.validate_evidence(task, 1, A64, ev)
        self.assertEqual(task, task_before)
        self.assertEqual(ev, ev_before)

    def test_result_has_no_mutation_link_to_evidence(self):
        ev = copy.deepcopy(self.fixture)
        out = contracts.validate_evidence(self.task(), 1, A64, ev)
        out["checks"][0]["ref"] = "changed"
        out["checks"].append({"id": "x", "result": "pass", "ref": "y"})
        self.assertEqual(ev["checks"][0]["ref"], "test-run-17")
        self.assertEqual(len(ev["checks"]), 1)


# ---------------------------------------------------------------------------
# compute_artifact_digest / compute_report_digest
# ---------------------------------------------------------------------------


class ArtifactDigestTests(ContractsCase):
    def setUp(self):
        super().setUp()
        self.fixture = json.loads((FIX / "artifact_consistency.json").read_text())

    def checkout(self, name):
        d = self.root / name
        d.mkdir()
        return d

    def write_file(self, root, rel, content):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content)
        return p

    def expected_digest(self, entries):
        return canonical_digest(
            {"entries": sorted(entries, key=lambda e: e["path"]), "kind": "files"}
        )

    def populate_fixture_checkout(self, root):
        for rel, text in self.fixture["files"].items():
            self.write_file(root, rel, text)
        return root

    def test_fixture_digest_two_independent_checkouts(self):
        digests = []
        for name in ("checkout_alpha", "checkout_beta"):
            root = self.populate_fixture_checkout(self.checkout(name))
            digest = contracts.compute_artifact_digest(
                root,
                self.fixture["writes"],
                deleted=self.fixture["deleted"],
            )
            self.assertEqual(digest, self.fixture["expected_files_digest"])
            digests.append(digest)
        self.assertEqual(digests[0], digests[1])
        # str repo_root is also accepted
        root = self.populate_fixture_checkout(self.checkout("checkout_str"))
        self.assertEqual(
            contracts.compute_artifact_digest(
                str(root), self.fixture["writes"], deleted=self.fixture["deleted"]
            ),
            self.fixture["expected_files_digest"],
        )

    def test_fixture_manual_manifest_digest(self):
        entries = [
            {
                "path": "src/api/handler.py",
                "sha256": sha_text(self.fixture["files"]["src/api/handler.py"]),
                "type": "file",
            },
            {
                "path": "src/api/new_untracked.py",
                "sha256": sha_text(self.fixture["files"]["src/api/new_untracked.py"]),
                "type": "file",
            },
            {"path": "src/api/removed.py", "sha256": None, "type": "deleted"},
        ]
        self.assertEqual(
            self.expected_digest(entries), self.fixture["expected_files_digest"]
        )

    def test_digest_without_deleted_marker_differs(self):
        root = self.populate_fixture_checkout(self.checkout("repo"))
        without = contracts.compute_artifact_digest(root, self.fixture["writes"])
        with_deleted = contracts.compute_artifact_digest(
            root, self.fixture["writes"], deleted=self.fixture["deleted"]
        )
        self.assertNotEqual(without, with_deleted)
        self.assertEqual(with_deleted, self.fixture["expected_files_digest"])
        # explicit deleted=None is same as omitting
        self.assertEqual(
            without,
            contracts.compute_artifact_digest(
                root, self.fixture["writes"], deleted=None
            ),
        )

    def test_report_digest_fixture(self):
        content = self.fixture["report_text"].encode("utf-8")
        self.assertEqual(
            contracts.compute_report_digest(content),
            self.fixture["expected_report_digest"],
        )
        # equals plain sha256 of exact bytes
        self.assertEqual(
            contracts.compute_report_digest(content),
            hashlib.sha256(content).hexdigest(),
        )

    def test_report_digest_validation(self):
        self.assertEqual(
            contracts.compute_report_digest(b""),
            hashlib.sha256(b"").hexdigest(),
        )
        self.assertEqual(
            contracts.compute_report_digest(b"\x00\xff\n"),
            hashlib.sha256(b"\x00\xff\n").hexdigest(),
        )
        for bad in ["text", bytearray(b"x"), memoryview(b"x"), None, 5, ["x"]]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    contracts.compute_report_digest(bad)

    def test_content_change_alters_digest(self):
        root = self.populate_fixture_checkout(self.checkout("repo"))
        base = contracts.compute_artifact_digest(root, ["src/api/"])
        (root / "src/api/new_untracked.py").write_text("VALUE = 43\n")
        modified = contracts.compute_artifact_digest(root, ["src/api/"])
        self.assertNotEqual(base, modified)
        self.write_file(root, "src/api/extra.py", "print('new')\n")
        added = contracts.compute_artifact_digest(root, ["src/api/"])
        self.assertNotEqual(modified, added)
        (root / "src/api/handler.py").unlink()
        removed = contracts.compute_artifact_digest(root, ["src/api/"])
        self.assertNotEqual(added, removed)
        # removing handler.py records it as deleted inside the directory manifest
        entries = [
            {"path": "src/api/extra.py", "sha256": sha_text("print('new')\n"), "type": "file"},
            {"path": "src/api/new_untracked.py", "sha256": sha_text("VALUE = 43\n"), "type": "file"},
        ]
        self.assertEqual(removed, self.expected_digest(entries))
        # binary content change
        self.write_file(root, "src/api/extra.py", b"\xff\x00\xfe")
        binary = contracts.compute_artifact_digest(root, ["src/api/"])
        self.assertNotEqual(binary, removed)
        entries[0]["sha256"] = hashlib.sha256(b"\xff\x00\xfe").hexdigest()
        self.assertEqual(binary, self.expected_digest(entries))

    def test_writes_order_and_overlap_dedup(self):
        root = self.populate_fixture_checkout(self.checkout("repo"))
        dir_only = contracts.compute_artifact_digest(root, ["src/api/"])
        overlapping = contracts.compute_artifact_digest(
            root,
            [
                "src/api/handler.py",
                "src/api/",
                "src/api/new_untracked.py",
            ],
        )
        self.assertEqual(dir_only, overlapping)
        reversed_order = contracts.compute_artifact_digest(
            root, ["src/api/new_untracked.py", "src/api/", "src/api/handler.py"]
        )
        self.assertEqual(dir_only, reversed_order)

    def test_missing_dir_and_file_entries(self):
        root = self.checkout("empty")
        digest = contracts.compute_artifact_digest(root, ["src/api/"])
        self.assertEqual(
            digest,
            self.expected_digest(
                [{"path": "src/api/", "sha256": None, "type": "deleted"}]
            ),
        )
        digest = contracts.compute_artifact_digest(root, ["src/api/removed.py"])
        self.assertEqual(
            digest,
            self.expected_digest(
                [{"path": "src/api/removed.py", "sha256": None, "type": "deleted"}]
            ),
        )
        digest = contracts.compute_artifact_digest(
            root, ["notes.md", "src/api/", "src/api/removed.py"]
        )
        self.assertEqual(
            digest,
            self.expected_digest(
                [
                    {"path": "notes.md", "sha256": None, "type": "deleted"},
                    {"path": "src/api/", "sha256": None, "type": "deleted"},
                    {"path": "src/api/removed.py", "sha256": None, "type": "deleted"},
                ]
            ),
        )

    def test_directory_spec_pointing_to_file_raises(self):
        root = self.checkout("repo")
        self.write_file(root, "plain.txt", "x")
        with self.assertRaises(ValueError):
            contracts.compute_artifact_digest(root, ["plain.txt/"])
        self.write_file(root, "src/api", "file-not-dir")
        with self.assertRaises(ValueError):
            contracts.compute_artifact_digest(root, ["src/api/"])

    def test_file_spec_pointing_to_directory_raises(self):
        root = self.checkout("repo")
        self.write_file(root, "src/api/a.py", "x")
        with self.assertRaisesRegex(ValueError, "Directory path must end with '/'"):
            contracts.compute_artifact_digest(root, ["src/api"])

    def test_nested_files_and_sorted_manifest(self):
        root = self.checkout("repo")
        self.write_file(root, "src/api/z.py", "z")
        self.write_file(root, "src/api/sub/a.py", "a")
        self.write_file(root, "src/api/a.txt", "t")
        self.write_file(root, "other/ignored.py", "ignored")
        digest = contracts.compute_artifact_digest(root, ["src/api/"])
        self.assertEqual(
            digest,
            self.expected_digest(
                [
                    {"path": "src/api/a.txt", "sha256": sha_text("t"), "type": "file"},
                    {"path": "src/api/sub/a.py", "sha256": sha_text("a"), "type": "file"},
                    {"path": "src/api/z.py", "sha256": sha_text("z"), "type": "file"},
                ]
            ),
        )

    def test_in_repo_symlink_recorded_deterministically(self):
        for name in ("repo_a", "repo_b"):
            root = self.checkout(name)
            self.write_file(root, "src/app/a.py", "A")
            self.write_file(root, "src/app/b.py", "B")
            self.write_file(root, "src/app/sub/c.py", "C")
            os.symlink("a.py", root / "src/app/link.py")
            os.symlink("sub", root / "src/app/dirlink")
            expected = self.expected_digest(
                [
                    {"path": "src/app/a.py", "sha256": sha_text("A"), "type": "file"},
                    {"path": "src/app/b.py", "sha256": sha_text("B"), "type": "file"},
                    {"path": "src/app/dirlink", "sha256": sha_text("sub"), "type": "symlink"},
                    {"path": "src/app/link.py", "sha256": sha_text("a.py"), "type": "symlink"},
                    {"path": "src/app/sub/c.py", "sha256": sha_text("C"), "type": "file"},
                ]
            )
            self.assertEqual(
                contracts.compute_artifact_digest(root, ["src/app/"]), expected
            )
            self.assertEqual(
                contracts.compute_artifact_digest(root, ["src/app/link.py"]),
                self.expected_digest(
                    [
                        {
                            "path": "src/app/link.py",
                            "sha256": sha_text("a.py"),
                            "type": "symlink",
                        }
                    ]
                ),
            )
        # changing symlink target changes digest of directory scope
        a_root = self.root / "repo_a"
        os.unlink(a_root / "src/app/link.py")
        os.symlink("b.py", a_root / "src/app/link.py")
        changed = contracts.compute_artifact_digest(a_root, ["src/app/"])
        b_root = self.root / "repo_b"
        original = contracts.compute_artifact_digest(b_root, ["src/app/"])
        self.assertNotEqual(changed, original)

    def test_broken_in_repo_symlink_recorded(self):
        root = self.checkout("repo")
        (root / "src/app").mkdir(parents=True)
        os.symlink("missing-target", root / "src/app/dead")
        self.assertEqual(
            contracts.compute_artifact_digest(root, ["src/app/"]),
            self.expected_digest(
                [
                    {
                        "path": "src/app/dead",
                        "sha256": sha_text("missing-target"),
                        "type": "symlink",
                    }
                ]
            ),
        )

    def test_in_repo_symlink_inside_scope_via_spec(self):
        root = self.checkout("repo")
        self.write_file(root, "real/inner.py", "INNER")
        self.write_file(root, "src/app/keep.py", "KEEP")
        os.symlink("../../real", root / "src/app/linked")
        # dir scope records linked symlink itself, not real/inner.py
        self.assertEqual(
            contracts.compute_artifact_digest(root, ["src/app/"]),
            self.expected_digest(
                [
                    {"path": "src/app/keep.py", "sha256": sha_text("KEEP"), "type": "file"},
                    {"path": "src/app/linked", "sha256": sha_text("../../real"), "type": "symlink"},
                ]
            ),
        )
        # file spec traverses an in-repo intermediate symlink
        self.assertEqual(
            contracts.compute_artifact_digest(root, ["src/app/linked/inner.py"]),
            self.expected_digest(
                [
                    {
                        "path": "src/app/linked/inner.py",
                        "sha256": sha_text("INNER"),
                        "type": "file",
                    }
                ]
            ),
        )

    def test_escaping_symlinks_raise(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("secret")
        root = self.checkout("repo")
        (root / "src/app").mkdir(parents=True)
        (root / "src/app/ok.py").write_text("OK")
        os.symlink(str(outside / "secret.txt"), root / "src/app/evil_file")
        # discovered escaping symlink inside declared directory scope
        with self.assertRaisesRegex(ValueError, "Symlink escapes repository"):
            contracts.compute_artifact_digest(root, ["src/app/"])
        # direct file spec to escaping symlink
        with self.assertRaisesRegex(ValueError, "Symlink escapes repository"):
            contracts.compute_artifact_digest(root, ["src/app/evil_file"])
        # intermediate traversed symlink pointing outside
        os.symlink(str(outside), root / "linked")
        with self.assertRaisesRegex(ValueError, "Symlink escapes repository"):
            contracts.compute_artifact_digest(root, ["linked/secret.txt"])
        with self.assertRaisesRegex(ValueError, "Symlink escapes repository"):
            contracts.compute_artifact_digest(root, ["linked/"])
        # dangling symlink resolving outside root
        os.symlink(str(self.root / "does_not_exist" / "x"), root / "src/app/dangling")
        with self.assertRaisesRegex(ValueError, "Symlink escapes repository"):
            contracts.compute_artifact_digest(root, ["src/app/dangling"])
        # relative escaping symlink inside scope
        rel_target = os.path.relpath(str(outside / "secret.txt"), str(root / "src/app"))
        os.symlink(rel_target, root / "src/app/rel_evil")
        with self.assertRaisesRegex(ValueError, "Symlink escapes repository"):
            contracts.compute_artifact_digest(root, ["src/app/"])

    def test_absolute_in_repo_symlink_allowed(self):
        root = self.checkout("repo")
        target = self.write_file(root, "src/app/real.py", "REAL")
        (root / "src/app").mkdir(parents=True, exist_ok=True)
        os.symlink(str(target), root / "src/app/abs_link")
        self.assertEqual(
            contracts.compute_artifact_digest(root, ["src/app/"]),
            self.expected_digest(
                [
                    {
                        "path": "src/app/abs_link",
                        "sha256": sha_text(str(target)),
                        "type": "symlink",
                    },
                    {"path": "src/app/real.py", "sha256": sha_text("REAL"), "type": "file"},
                ]
            ),
        )

    def test_dot_git_segments_skipped_in_directory_scope(self):
        root = self.checkout("repo")
        self.write_file(root, "src/api/a.py", "A")
        self.write_file(root, "src/api/.git/config", "[core]")
        self.write_file(root, "src/api/.git/objects/ab/cdef", "obj")
        self.write_file(root, "src/api/nested/.GIT/HEAD", "ref")
        # note: on case-insensitive filesystems nested/.GIT and nested/.git are same
        self.assertEqual(
            contracts.compute_artifact_digest(root, ["src/api/"]),
            self.expected_digest(
                [
                    {"path": "src/api/a.py", "sha256": sha_text("A"), "type": "file"},
                ]
            ),
        )

    def test_explicit_deleted_must_be_covered_by_writes(self):
        root = self.checkout("repo")
        self.write_file(root, "src/api/a.py", "A")
        for writes, deleted in [
            (["src/api/"], ["src/other/gone.py"]),
            (["src/api/"], ["src/apis/gone.py"]),
            (["src/api/"], ["README.md"]),
            (["src/api/a.py"], ["src/api/b.py"]),
            (["src/api/a.py"], ["src/api/a.py"]),
            (["src/lib/a.py"], ["src/lib"]),
            (["src/lib/"], ["src"]),
            (["src/lib/"], ["src/lib"]),
            (["a"], ["a/garbage"]),
        ]:
            with self.subTest(writes=writes, deleted=deleted):
                with self.assertRaises(ValueError):
                    contracts.compute_artifact_digest(root, writes, deleted=deleted)

        self.write_file(root, "a", "content")
        with self.assertRaises(ValueError):
            contracts.compute_artifact_digest(root, ["a"], deleted=["a/garbage"])

    def test_explicit_deleted_still_on_disk_raises(self):
        root = self.checkout("repo")
        self.write_file(root, "src/api/a.py", "A")
        with self.assertRaises(ValueError):
            contracts.compute_artifact_digest(
                root, ["src/api/"], deleted=["src/api/a.py"]
            )
        self.write_file(root, "src/api/sub/b.py", "B")
        with self.assertRaises(ValueError):
            contracts.compute_artifact_digest(
                root, ["src/api/"], deleted=["src/api/sub/b.py"]
            )

    def test_explicit_deleted_validation(self):
        root = self.checkout("repo")
        self.write_file(root, "src/api/a.py", "A")
        for deleted in [
            ["src/api/sub/"],
            ["src/api/"],
            ["../escape.py"],
            ["/abs.py"],
            [""],
            [1],
            "src/api/gone.py",
            {"path": "src/api/gone.py"},
        ]:
            with self.subTest(deleted=deleted):
                with self.assertRaises(ValueError):
                    contracts.compute_artifact_digest(
                        root, ["src/api/"], deleted=deleted
                    )

    def test_explicit_deleted_recorded_with_file_and_dir_writes(self):
        root = self.checkout("repo")
        self.write_file(root, "src/api/a.py", "A")
        digest = contracts.compute_artifact_digest(
            root,
            ["src/api/", "README.md"],
            deleted=["src/api/removed.py", "README.md"],
        )
        self.assertEqual(
            digest,
            self.expected_digest(
                [
                    {"path": "README.md", "sha256": None, "type": "deleted"},
                    {"path": "src/api/a.py", "sha256": sha_text("A"), "type": "file"},
                    {"path": "src/api/removed.py", "sha256": None, "type": "deleted"},
                ]
            ),
        )

    def test_directory_spec_missing_with_explicit_deleted_child(self):
        root = self.checkout("repo")
        digest = contracts.compute_artifact_digest(
            root, ["src/api/"], deleted=["src/api/removed.py"]
        )
        self.assertEqual(
            digest,
            self.expected_digest(
                [
                    {"path": "src/api/", "sha256": None, "type": "deleted"},
                    {"path": "src/api/removed.py", "sha256": None, "type": "deleted"},
                ]
            ),
        )

    def test_writes_validation(self):
        root = self.populate_fixture_checkout(self.checkout("repo"))
        for writes in [
            [],
            "src/api/",
            None,
            None,
            ["../x"],
            ["/abs"],
            ["src/api/", "src/api/"],
            [1],
            [""],
        ]:
            with self.subTest(writes=writes):
                with self.assertRaises(ValueError):
                    contracts.compute_artifact_digest(root, writes)

    def test_repo_root_validation(self):
        missing = self.root / "does-not-exist"
        with self.assertRaises(ValueError):
            contracts.compute_artifact_digest(missing, ["src/api/"])
        file_root = self.write_file(self.root, "plainfile", "x")
        with self.assertRaises(ValueError):
            contracts.compute_artifact_digest(file_root, ["src/api/"])
        with self.assertRaises(ValueError):
            contracts.compute_artifact_digest(None, ["src/api/"])


# ---------------------------------------------------------------------------
# affected
# ---------------------------------------------------------------------------


class AffectedTests(ContractsCase):
    def graph(self, edges):
        return {k: {"depends_on": list(v)} for k, v in edges.items()}

    def test_chain_and_independent(self):
        tasks = self.graph(
            {"api": [], "ui": ["api"], "review": ["ui"], "docs": []}
        )
        self.assertEqual(contracts.affected(tasks, "api"), ["api", "review", "ui"])
        self.assertEqual(contracts.affected(tasks, "docs"), ["docs"])
        self.assertEqual(contracts.affected(tasks, "ui"), ["review", "ui"])
        self.assertEqual(contracts.affected(tasks, "review"), ["review"])

    def test_multiple_branches_sorted(self):
        tasks = self.graph(
            {"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"], "e": []}
        )
        self.assertEqual(contracts.affected(tasks, "a"), ["a", "b", "c", "d"])
        self.assertEqual(contracts.affected(tasks, "b"), ["b", "d"])
        self.assertEqual(contracts.affected(tasks, "e"), ["e"])

    def test_diamond_with_shared_dependent(self):
        tasks = self.graph(
            {
                "a": [],
                "b": ["a"],
                "c": ["a"],
                "d": ["b"],
                "e": ["c", "b"],
                "f": ["d", "e", "a"],
                "g": [],
            }
        )
        self.assertEqual(contracts.affected(tasks, "a"), ["a", "b", "c", "d", "e", "f"])
        self.assertEqual(contracts.affected(tasks, "g"), ["g"])

    def test_unknown_task_raises(self):
        tasks = self.graph({"api": []})
        for bad in ["missing", "", "API", 5, None, ["api"]]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    contracts.affected(tasks, bad)
        with self.assertRaises(ValueError):
            contracts.affected({}, "api")

    def test_invalid_tasks_raises(self):
        for bad in [[], None, "tasks", {"a": "not-a-dict"}, {"a": {"depends_on": "b"}}]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    contracts.affected(bad, "a")
        for item in [[1], [None], ["a", 2]]:
            with self.subTest(item=item):
                with self.assertRaises(ValueError):
                    contracts.affected({"a": {"depends_on": item}}, "a")

    def test_cycle_terminates_safely(self):
        two_cycle = self.graph({"a": ["b"], "b": ["a"], "z": []})
        self.assertEqual(contracts.affected(two_cycle, "a"), ["a", "b"])
        self.assertEqual(contracts.affected(two_cycle, "z"), ["z"])
        self_cycle = self.graph({"x": ["x"]})
        self.assertEqual(contracts.affected(self_cycle, "x"), ["x"])
        three = self.graph({"a": ["c"], "b": ["a"], "c": ["b"]})
        self.assertEqual(contracts.affected(three, "a"), ["a", "b", "c"])
        # cycle with a dependent hanging off it
        mixed = self.graph({"a": ["b"], "b": ["a"], "c": ["b"]})
        self.assertEqual(contracts.affected(mixed, "a"), ["a", "b", "c"])

    def test_missing_dependency_reference_ignored(self):
        tasks = self.graph({"a": ["ghost"], "b": []})
        self.assertEqual(contracts.affected(tasks, "a"), ["a"])
        self.assertEqual(contracts.affected(tasks, "b"), ["b"])

    def test_does_not_mutate_tasks(self):
        tasks = self.graph({"api": [], "ui": ["api"], "docs": []})
        before = copy.deepcopy(tasks)
        contracts.affected(tasks, "api")
        self.assertEqual(tasks, before)

    def test_validate_order_non_string_keys_raise_value_error(self):
        base = {
            "id": "api",
            "role": "backend",
            "depends_on": [],
            "writes": ["src/api/"],
            "checks": ["unit"],
        }
        for bad in (
            {**base, 42: "num"},
            {**base, 42: "num", "extra": "str"},
        ):
            with self.assertRaises(ValueError):
                contracts.validate_order(bad)


if __name__ == "__main__":
    import unittest

    unittest.main()
