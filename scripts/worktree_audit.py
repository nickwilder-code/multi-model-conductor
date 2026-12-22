#!/usr/bin/env python3
"""Read-only worktree inventory. No operation removes files or refs."""

import argparse
import json
import os
from pathlib import Path
import subprocess


def git(path, *args):
    command = ["git", "--no-optional-locks", "-C", str(path), *args]
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise ValueError(
            result.stderr.decode(errors="replace").strip() or "Git query failed"
        )
    return os.fsdecode(result.stdout).rstrip("\n")


def worktrees(root):
    for block in git(root, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        if block:
            yield dict(
                (k, v) for k, _, v in (f.partition(" ") for f in block.split("\0"))
            )


def audit(args):
    root = Path(git(args.repo, "rev-parse", "--show-toplevel")).resolve()
    target = git(
        root, "rev-parse", "--verify", "--end-of-options", args.target + "^{commit}"
    )
    trees = list(worktrees(root))
    main = Path(trees[0]["worktree"]).resolve()
    owned = {}
    if args.manifest or args.run_id:
        if not (args.manifest and args.run_id):
            raise ValueError("Provide both --manifest and --run-id")
        data = json.loads(Path(args.manifest).read_text())
        if data["run_id"] != args.run_id or data["repo"] != str(main):
            raise ValueError("Run or repository mismatch")
        for record in data["owned_worktrees"]:
            path = Path(record["path"])
            if path in owned or not path.is_absolute() or path.resolve() != path:
                raise ValueError("Expected unique canonical paths")
            owned[path] = record
    results = []
    for tree in trees[1:]:
        path = Path(tree["worktree"]).resolve()
        branch = tree.get("branch", "").removeprefix("refs/heads/")
        row = dict(path=str(path), branch=branch, verdict="BLOCKED")
        results.append(row)
        if (
            path == root
            or path == main
            or path == Path.cwd()
            or path in Path.cwd().parents
        ):
            row["verdict"] = "PROTECTED"
        elif path not in owned:
            row["verdict"] = "UNOWNED"
        elif (
            not branch
            or owned[path]["branch"] != branch
            or "locked" in tree
            or "prunable" in tree
        ):
            row["reason"] = "Branch mismatch, locked, detached or unavailable"
        else:
            base = owned[path]["base_commit"]
            if (
                git(
                    path,
                    "rev-parse",
                    "--verify",
                    "--end-of-options",
                    base + "^{commit}",
                )
                != base
            ):
                raise ValueError("Expected full base commit")
            head = tree["HEAD"]
            changes = git(
                path,
                "status",
                "--porcelain=v1",
                "-z",
                "--ignored",
                "--untracked-files=all",
                "--ignore-submodules=none",
            )
            row["dirty_or_ignored"] = bool(changes)
            row["unmerged"] = int(
                git(root, "rev-list", "--count", target + ".." + head)
            )
            if (
                git(path, "rev-parse", "HEAD") != head
                or git(root, "merge-base", base, head) != base
            ):
                row["reason"] = "Head changed or base mismatch"
            elif not changes and not row["unmerged"]:
                row["verdict"] = "REVIEW_ONLY"
            elif row["unmerged"]:
                row["reason"] = (
                    "Verify history manually, including cherry-pick or squash"
                )
    missing = owned.keys() - {Path(r["path"]) for r in results}
    for path in sorted(missing):
        results.append(
            dict(path=str(path), verdict="BLOCKED", reason="Missing or main worktree")
        )
    return dict(dry_run=True, target_sha=target, secondary_worktrees=results)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("command", choices=["audit", "cleanup"])
    parser.add_argument("--repo", default=".")
    parser.add_argument("--target", default="HEAD")
    parser.add_argument("--manifest")
    parser.add_argument("--run-id")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--format", choices=["json", "md"], default="json")
    args = parser.parse_args()
    try:
        result = audit(args)
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        AttributeError,
        IndexError,
    ) as exc:
        parser.error(str(exc))
    if args.format == "json":
        print(json.dumps(result, ensure_ascii=True, indent=2))
    else:
        print("Read-only preview @", result["target_sha"])
        for item in result["secondary_worktrees"]:
            print("-", item["verdict"], repr(item["path"]), item.get("reason", ""))
