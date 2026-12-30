#!/usr/bin/env python3
"""Inspect, install or verify Multi-Model Conductor without network access."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

NAME = "multi-model-conductor"
VERSION = "2.1.0-rc.2"
ROOT = Path(__file__).resolve().parent
FILES = """SKILL.md INSTALL.md LICENSE SECURITY.md install.py
agents/openai.yaml config/default.json presets/neon-astra.json
references/audit.md references/lifecycle.md references/routing.md references/t3code-adapter.md references/runtime-v3.md
scripts/arena_scores.py scripts/common.py scripts/contracts.py scripts/events.py scripts/history.py scripts/jev_decide.py
scripts/modeldial_scores.py scripts/recommend.py scripts/run_state.py scripts/scheduler.py scripts/worktree_audit.py
scripts/strategy.py scripts/handoff.py references/coordination.md
templates/explorer.md templates/implementation-spec.md templates/dashboard.md templates/reviewer.md templates/summary.md templates/worker.md""".split()


def target(args):
    if args.dest:
        if args.agent != "auto":
            raise ValueError("--dest is a skills root, use it without --agent")
        return "custom", Path(args.dest).expanduser().resolve() / NAME
    base = Path(args.project).expanduser().resolve() if args.project else Path.home()
    if not base.is_dir():
        raise ValueError("Project must be an existing directory")
    agent = args.agent
    if agent == "auto":
        codex = bool(os.getenv("CODEX_THREAD_ID") or os.getenv("CODEX_SHELL"))
        claude = bool(os.getenv("CLAUDECODE") or os.getenv("CLAUDE_CODE_ENTRYPOINT"))
        if codex == claude:
            return None, None
        agent = "codex" if codex else "claude-code"
    directory = base / (".claude" if agent == "claude-code" else ".agents") / "skills"
    if args.project and not directory.resolve().is_relative_to(base):
        raise ValueError("Project skills root escapes project")
    path = directory / NAME
    if agent == "codex" and not args.project and not os.path.lexists(path):
        legacy = (
            Path(os.getenv("CODEX_HOME") or base / ".codex").expanduser()
            / "skills"
            / NAME
        )
        if os.path.lexists(legacy):
            path = legacy
    return agent, path


def matches(path):
    if not path.is_dir() or not (path / "scripts").is_dir():
        return False
    for entry in (path / "scripts").iterdir():
        if entry.name != "__pycache__" and "scripts/" + entry.name not in FILES:
            return False
    if any(not (path / f).resolve().is_relative_to(path.resolve()) for f in FILES):
        return False
    return all(
        (path / f).is_file() and (path / f).read_bytes() == (ROOT / f).read_bytes()
        for f in FILES
    )


def demo(root):
    command = [
        sys.executable,
        "-B",
        "-E",
        "-S",
        str(root / "scripts/recommend.py"),
        "--offline",
        "--preset",
        "neon-astra",
        "--caps-json",
        json.dumps([{"model": "gpt-6.2-sol", "efforts": ["medium"]}]),
    ]
    with tempfile.TemporaryDirectory() as home:
        env = dict(os.environ, HOME=home, USERPROFILE=home, PYTHONNOUSERSITE="1")
        proc = subprocess.run(
            command, cwd=home, capture_output=True, text=True, env=env, timeout=20
        )
    if proc.returncode:
        raise ValueError("Offline recommendation failed: " + proc.stderr.strip()[:300])
    row = json.loads(proc.stdout)["recommended"]
    if not row or row.get("model") != "gpt-6.2-sol" or row.get("effort") != "medium":
        raise ValueError("Unexpected offline recommendation")
    return dict(status="verified", offline=True, effort=row["effort"], dispatched=False)


def execute(args):
    if args.dry_run and args.command != "install":
        raise ValueError("--dry-run applies only to install")
    if args.command == "demo":
        return dict(path=str(ROOT), **demo(ROOT))
    agent, path = target(args)
    if not path:
        return dict(
            status="choose_target", choices=["codex", "claude-code", "universal"]
        )
    info = dict(
        agent=agent,
        path=str(path),
        scope="custom" if args.dest else "project" if args.project else "user",
    )
    if os.path.lexists(path):
        if not matches(path):
            return dict(info, status="conflict")
        if args.command == "verify":
            return dict(info, **demo(path))
        return dict(info, status="present")
    if args.command != "install":
        return dict(info, status="missing")
    if args.dry_run:
        return dict(info, status="planned")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".conductor-") as temp:
        staging = Path(temp) / "payload"
        for f in FILES:
            source = ROOT / f
            if source.is_symlink() or not source.resolve().is_relative_to(ROOT):
                raise ValueError("Unexpected source link: " + f)
            dest = staging / f
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
        demo(staging)
        if os.path.lexists(path):
            return dict(info, status="conflict")
        staging.rename(path)
    return dict(info, status="installed", offline=True, dispatched=False)


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("command", choices=["check", "install", "verify", "demo"])
    p.add_argument(
        "--agent", choices=["auto", "codex", "claude-code", "universal"], default="auto"
    )
    group = p.add_mutually_exclusive_group()
    group.add_argument("--project", metavar="PROJECT_ROOT")
    group.add_argument("--dest", metavar="SKILLS_ROOT")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()
    try:
        result = execute(args)
    except (
        OSError,
        ValueError,
        subprocess.SubprocessError,
        RuntimeError,
        KeyError,
    ) as exc:
        result = dict(status="error", message=str(exc))
    result.update(name=NAME, version=VERSION)
    print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    if result["status"] in ("conflict", "choose_target", "error") or (
        args.command == "verify" and result["status"] == "missing"
    ):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
