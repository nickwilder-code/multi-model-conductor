import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
NAME = "multi-model-conductor"


class Installation(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.env = {
            k: v for k, v in os.environ.items() if not k.startswith(("CODEX", "CLAUDE"))
        }
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home))
        self.dest = self.home / ".agents/skills" / NAME

    def invoke(self, *args, code=0):
        p = subprocess.run(
            [sys.executable, "-B", ROOT / "install.py", *args, "--json"],
            cwd=self.home,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, code, p.stderr + p.stdout)
        return json.loads(p.stdout)

    def test_install(self):
        self.env["CODEX_THREAD_ID"] = "demo"
        self.assertEqual(self.invoke("check")["status"], "missing")
        self.assertEqual(self.invoke("install", "--dry-run")["status"], "planned")
        self.assertFalse(self.dest.parent.exists())
        self.assertEqual(self.invoke("install")["status"], "installed")
        self.assertTrue((self.dest / "agents/openai.yaml").is_file())
        self.assertFalse((self.dest / "tests").exists())
        self.assertEqual(self.invoke("install")["status"], "present")
        self.assertEqual(self.invoke("verify")["status"], "verified")
        (self.dest / "SKILL.md").write_text("user")
        self.assertEqual(self.invoke("install", code=2)["status"], "conflict")
        self.assertEqual((self.dest / "SKILL.md").read_text(), "user")

    def test_installed_coordination_example(self):
        self.invoke("install", "--agent", "codex")
        self.invoke("verify", "--agent", "codex")

        def run(script, *args):
            return json.loads(
                subprocess.check_output(
                    [sys.executable, "-B", self.dest / "scripts" / script, *args],
                    cwd=self.home,
                    env=self.env,
                    text=True,
                )
            )

        plan = run("strategy.py", "--work", "api:backend", "--risk", "high")
        self.assertIn("api", [task["id"] for task in plan["tasks"]])
        template = (self.dest / "templates/implementation-spec.md").read_text(
            encoding="utf-8"
        )
        spec = self.home / "spec.json"
        spec.write_text(template.split("```json")[1].split("```")[0], encoding="utf-8")
        repo, checkout = self.home / "source", self.home / "worker"
        for folder in (repo, checkout):
            folder.mkdir()
            (folder / "service.py").write_text("def lookup():\n    return 2\n")
        pack = self.home / "pack.json"
        built = run(
            "handoff.py",
            "build",
            "--repo",
            repo,
            "--input",
            spec,
            "--output",
            pack,
            "--parallel",
        )
        brief = run(
            "handoff.py",
            "read",
            "--repo",
            checkout,
            "--input",
            pack,
            "--task",
            "api",
            "--revision",
            built["revision"],
        )
        self.assertEqual(brief["task_id"], "api")
        review = run("handoff.py", "review", "--input", pack)
        self.assertEqual(set(review), {"requirement", "contracts", "acceptance"})

    def test_claude_project(self):
        self.env["CLAUDECODE"] = "1"
        project = self.home / "my project"
        project.mkdir()
        self.invoke("install", "--project", project)
        self.assertTrue((project / ".claude/skills" / NAME / "SKILL.md").is_file())
        self.assertFalse(self.dest.exists())

    def test_legacy(self):
        self.env["CODEX_HOME"] = str(self.home / "codex")
        link = self.home / "codex/skills" / NAME
        link.parent.mkdir(parents=True)
        link.symlink_to(ROOT, target_is_directory=True)
        self.assertEqual(
            self.invoke("install", "--agent", "codex")["status"], "present"
        )
        self.assertFalse(self.dest.exists())

    def test_ambiguous(self):
        self.env.update(CLAUDECODE="1", CODEX_THREAD_ID="demo")
        self.assertEqual(self.invoke("install", code=2)["status"], "choose_target")
        self.assertFalse(self.dest.exists())

    def test_explicit_root(self):
        self.invoke("install", "--dest", self.home / "skills")
        self.assertTrue(
            (self.home / "skills" / NAME / "references/routing.md").exists()
        )

    def test_demo(self):
        self.assertEqual(self.invoke("demo")["status"], "verified")
        self.assertFalse(self.dest.exists())

    def test_project_link_escape(self):
        project = self.home / "checkout"
        project.mkdir()
        (project / ".agents").symlink_to(self.home, target_is_directory=True)
        self.invoke("install", "--agent", "codex", "--project", project, code=2)
        self.assertFalse((self.home / "skills").exists())

    def test_untrusted_extra_module(self):
        self.invoke("install", "--agent", "codex")
        (self.dest / "scripts" / "json.py").write_text(
            "raise RuntimeError('unexpected module')"
        )
        self.assertEqual(
            self.invoke("verify", "--agent", "codex", code=2)["status"], "conflict"
        )
