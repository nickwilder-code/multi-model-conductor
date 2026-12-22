import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

S = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(S))
import jev_decide  # noqa: E402


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cache = self.root / ".cache/multi-model-conductor-v2"
        self.cache.mkdir(parents=True)

    def cli(self, script, *args, ok=True):
        proc = subprocess.run(
            [sys.executable, "-B", S / (script + ".py"), *args],
            cwd=self.root,
            capture_output=True,
            text=True,
            env=dict(os.environ, HOME=str(self.root)),
        )
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("Traceback", proc.stderr)


class Safety(Case):
    def test_disabled_even_with_key(self):
        with (
            patch.object(jev_decide, "load_key", return_value="dummy") as key,
            patch("urllib.request.urlopen") as request,
        ):
            self.assertFalse(jev_decide.call("private", {})["ok"])
            key.assert_not_called()
            request.assert_not_called()

    def test_jevs_cli(self):
        self.assertTrue(self.cli("jev_decide", "gate", "--state", "dummy")["fallback"])

    def test_audit(self):
        repo = self.root / "repo"
        repo.mkdir()

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", repo, *args], text=True, stderr=subprocess.PIPE
            ).strip()

        git("init", "-q")
        git(
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "--allow-empty",
            "-qm",
            "base",
        )
        for name in ["active", "other", "owned"]:
            git("worktree", "add", "-qb", name, self.root / name)
        owned = self.root / "owned"
        manifest = self.root / "resources.json"
        manifest.write_text(
            json.dumps(
                dict(
                    run_id="r",
                    repo=str(repo),
                    owned_worktrees=[
                        dict(
                            path=str(self.root / n),
                            branch=n,
                            base_commit=git("rev-parse", "HEAD"),
                        )
                        for n in ["active", "owned"]
                    ],
                )
            )
        )
        args = ["--repo", self.root / "active", "--manifest", manifest, "--run-id", "r"]

        def audit():
            return {
                Path(w["path"]).name: w["verdict"]
                for w in self.cli("worktree_audit", "audit", *args, "--format", "json")[
                    "secondary_worktrees"
                ]
            }

        self.assertEqual(
            audit(), dict(active="PROTECTED", other="UNOWNED", owned="REVIEW_ONLY")
        )
        (repo / ".git/info/exclude").write_text(".env\n")
        (owned / ".env").write_text("dummy")
        self.assertEqual(audit()["owned"], "BLOCKED")
        self.cli("worktree_audit", "cleanup", *args, "--apply", ok=False)
        self.assertTrue((owned / ".env").exists())
        self.cli("worktree_audit", "audit", *args, "--run-id", "wrong", ok=False)


class Router(Case):
    def setUp(self):
        super().setUp()
        entries, metrics, rows = [], {}, []
        for i, (name, score, cost, ms) in enumerate(
            [
                ("strong", 95, 5, 50000),
                ("cheap", 73, 0, 30000),
                ("quick", 80, 2, 5000),
                ("weak", 10, 1, 7000),
            ]
        ):
            entries.append(
                dict(
                    model_id=name,
                    candidate_id=name,
                    reasoning_effort="high",
                    overall_score=score,
                    backend_score=score,
                    knowledge_score=score,
                    adopted_scoring_release=True,
                )
            )
            metrics[name] = {
                "overall": dict(estimated_api_cost_usd=cost, elapsed_ms=ms)
            }
            rows.append(dict(model_name=name + " (high)", rating=score, rank=i + 1))
        self.arena = self.cache / "arena_leaderboard.json"
        self.md = self.cache / "modeldial_overview.json"
        self.arena.write_text(json.dumps({"boards": {"coding": rows}}))
        self.md.write_text(
            json.dumps(dict(snapshot=dict(entries=entries), metrics=metrics))
        )
        self.caps = [
            dict(model=n, efforts=["high"])
            for n in ["strong", "quick", "cheap", "weak"]
        ]

    def route(self, *args, ok=True):
        return self.cli(
            "recommend", "--offline", "--caps-json", json.dumps(self.caps), *args, ok=ok
        )

    def test_modes(self):
        for mode, expected in [
            ("auto", "strong"),
            ("quality", "strong"),
            ("economy", "cheap"),
            ("fast", "quick"),
        ]:
            result = self.route("--mode", mode, "--difficulty", "3")
            self.assertEqual(result["recommended"]["model"], expected)
            self.assertEqual(len(result["recommended"]["sources"]), 2)

    def test_constraints(self):
        self.caps = [
            dict(model="strong", efforts=["low"]),
            dict(model="cheap", canRunChildTask=False),
            self.caps[-1],
        ]
        r = self.route("--difficulty", "5")
        self.assertIsNone(r["recommended"])
        self.assertEqual(len(r["excluded"]), 3)

    def test_default_does_not_set_effort(self):
        self.caps = ["strong"]
        self.assertIsNone(self.route()["recommended"]["effort"])

    def test_offline(self):
        self.arena.unlink()
        self.assertEqual(self.route()["recommended"]["sources"], ["modeldial"])
        self.md.unlink()
        self.assertIsNone(self.route()["recommended"])
        self.assertEqual(
            self.route("--model", "cheap")["recommended"]["model"], "cheap"
        )
        self.assertIsNone(self.route("--model", "other")["recommended"])

    def test_custom(self):
        self.caps = [
            dict(model="gpt-6.3-astra", efforts=["high"]),
            dict(model="gpt-6.2-sol", efforts=["medium"]),
        ]
        self.assertIsNone(self.route()["recommended"])
        args = ["--mode", "custom", "--preset", "neon-astra"]
        self.assertEqual(self.route(*args)["recommended"]["effort"], "medium")
        self.assertEqual(
            self.route(*args, "--difficulty", "4")["recommended"]["effort"], "high"
        )

    def test_validation(self):
        for flag, value in [
            ("--cost-weight", "1.2"),
            ("--difficulty", "nan"),
            ("--goal-weights", '{"invalid":1}'),
        ]:
            self.route(flag, value, ok=False)

    def test_mismatch_explained(self):
        self.caps = [dict(model="strong", efforts=["low"])]
        self.assertEqual(
            self.route()["excluded"][0]["reason"], "no benchmark for supported efforts"
        )
        self.assertIsNone(
            self.route("--model", "strong", "--effort", "high")["recommended"]
        )

    def test_config_offline_and_single_board(self):
        file = self.root / "settings.json"
        file.write_text(
            json.dumps(dict(mode="fast", privacy=dict(allow_remote_benchmarks=False)))
        )
        for board in ["arena", "modeldial"]:
            output = self.cli(
                board + "_scores", "match", "--models", "strong,quick", "--config", file
            )
            self.assertEqual(output["recommended"]["sources"], [board])
            self.cli(board + "_scores", "top", "--config", file, "--format", "json")
        self.cli(
            "recommend", "--config", file, "--refresh", "--models", "strong", ok=False
        )

    def test_corrupt_and_stale_cache(self):
        self.md.write_text("not json")
        os.utime(self.arena, (1, 1))
        row = self.route()["recommended"]
        self.assertLess(row["confidence"], 0.85)
        self.assertEqual(row["sources"], ["arena"])

    def test_host_option_key(self):
        self.caps = {
            "providers": [
                dict(
                    providerInstanceId="p",
                    models=[
                        dict(
                            id="strong",
                            options=[
                                dict(id="reasoningEffort", values=["_t3/empty", "high"])
                            ],
                        )
                    ],
                )
            ]
        }
        self.assertEqual(self.route()["recommended"]["optionKey"], "reasoningEffort")

    def test_review_panel(self):
        self.caps = [
            dict(model="gemini-4-neon", efforts=["high"]),
            dict(model="gpt-6.3-astra", efforts=["xhigh"]),
        ]
        self.assertEqual(
            len(self.route("--preset", "neon-astra", "--role", "review")["panel"]), 2
        )

    def test_role_and_alias(self):
        a = self.route("--goal-weights", '{"reasoning":1}')
        b = self.route("--goal-weights", '{"knowledge":1}')
        self.assertEqual(a, b)
        self.assertIsNone(self.route("--goal-weights", '{"agent":1}')["recommended"])
