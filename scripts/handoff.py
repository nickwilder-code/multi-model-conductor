#!/usr/bin/env python3
"""Local code coordinates and versioned, task-scoped implementation briefs."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import subprocess
import sys
from run_state import identifier

SHARED = ("requirement", "contracts", "acceptance")
LIMIT = 2 * 1024 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def text(value):
    require(isinstance(value, str) and value.strip(), "Expected non-empty text")
    return value


def array(value, empty=False):
    require(
        isinstance(value, list) and (empty or value),
        "Expected a list with the required entries",
    )
    for item in value:
        text(item)
    return value


def path_in(root, name):
    path = Path(text(name))
    require(
        not path.is_absolute()
        and not PureWindowsPath(name).drive
        and "\\" not in name
        and path.parts,
        "Expected repository-relative path",
    )
    current = root
    for part in path.parts:
        key = part.lower()
        require(
            key
            not in (
                "..",
                ".git",
                ".ssh",
                ".aws",
                ".gnupg",
                ".npmrc",
                ".netrc",
                "id_rsa",
                "id_ed25519",
                "credentials.json",
            )
            and not key.startswith(".env")
            and not key.endswith((".pem", ".key", ".p12", ".pfx")),
            "Protected path",
        )
        current = current / part
        require(not current.is_symlink(), "Symlinks are not supported")
    require(current.resolve().is_relative_to(root), "Path escaped repository")
    return current


def source(root, name):
    file = path_in(root, name)
    require(
        file.is_file() and file.stat().st_size <= LIMIT,
        "Expected regular text file up to 2 MiB",
    )
    raw = file.read_bytes()
    require(b"\0" not in raw, "Binary file")
    return raw.decode("utf-8").splitlines(), hashlib.sha256(raw).hexdigest()


def locate(root, files, term):
    text(term)
    require(len(files) <= 64, "Narrow the file list to at most 64 files")
    hits = []
    for name in dict.fromkeys(files):
        lines, _ = source(root, name)
        indexes = [i for i, line in enumerate(lines, 1) if term in line]
        if indexes:
            hits.append(dict(path=name, lines=indexes[:20]))
            if len(indexes) > 20:
                hits[-1]["truncated"] = True
    return dict(matches=hits)


def anchor(root, row):
    require(
        set(row) == {"path", "symbol", "lines", "purpose"},
        "Expected path, symbol, lines and purpose",
    )
    text(row["purpose"])
    lines, digest = source(root, row["path"])
    start, end = row["lines"]
    require(
        type(start) is int and type(end) is int and 1 <= start <= end <= len(lines),
        "Invalid anchor range",
    )
    require(
        any(text(row["symbol"]) in line for line in lines[start - 1 : end]),
        "Anchor symbol missing in range",
    )
    return dict(row, sha256=digest)


def validate_task(root, task, anchors):
    fields = {"goal", "read", "writes", "decisions", "non_goals", "steps", "tests"}
    require(
        fields <= set(task) <= fields | {"rejected", "excluded", "questions"},
        "Invalid task fields",
    )
    text(task["goal"])
    for key in ("decisions", "non_goals", "steps"):
        array(task[key])
    for key in ("rejected", "excluded", "questions"):
        array(task.get(key, []), empty=True)
    for ref in array(task["read"]):
        require(ref in anchors, "Unknown anchor")
    for name in array(task["writes"]):
        path_in(root, name)
    require(isinstance(task["tests"], list) and task["tests"], "Missing test cases")
    for check in task["tests"]:
        require(
            set(check) == {"command", "expect"},
            "Each check needs a command and expected result",
        )
        text(check["command"])
        text(check["expect"])


def fingerprint(data):
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def build(root, data, parallel):
    require(
        set(data) == set(SHARED) | {"anchors", "tasks"},
        "Unexpected or missing spec fields",
    )
    text(data["requirement"])
    array(data["contracts"])
    array(data["acceptance"])
    for key in ("anchors", "tasks"):
        require(isinstance(data[key], dict) and data[key], "Expected non-empty " + key)
    anchors = {identifier(k): anchor(root, v) for k, v in data["anchors"].items()}
    owners = {}
    directories = set()
    for task_id, task in data["tasks"].items():
        identifier(task_id)
        validate_task(root, task, anchors)
        if parallel:
            for name in task["writes"]:
                path = path_in(root, name)
                require(not path.is_dir(), "List individual output files")
                key = path.as_posix().casefold()
                parents = {p.as_posix().casefold() for p in path.parents}
                require(
                    key not in directories
                    and parents.isdisjoint(owners)
                    and owners.setdefault(key, task_id) == task_id,
                    "Overlapping writes: serialize these tasks",
                )
                directories.update(parents)
    try:
        base = subprocess.check_output(
            ["git", "-C", root, "rev-parse", "--verify", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        base = None
    pack = dict(data, anchors=anchors, base_commit=base, schema=1)
    pack["revision"] = fingerprint(pack)
    return pack


def extract(root, data, task_id):
    rev = data.pop("revision")
    require(
        data["schema"] == 1 and rev == fingerprint(data),
        "Stale or modified context pack",
    )
    shared = {k: data[k] for k in SHARED}
    if task_id is None:
        return shared
    task = data["tasks"][identifier(task_id)]
    validate_task(root, task, data["anchors"])
    scoped = {}
    for key in task["read"]:
        row = data["anchors"][key].copy()
        expected = row.pop("sha256")
        require(
            source(root, row["path"])[1] == expected,
            "Stale anchor " + key + "; recheck code and rebuild",
        )
        scoped[key] = row
    out = dict(
        shared,
        revision=rev,
        base_commit=data["base_commit"],
        task_id=task_id,
        task=task,
        anchors=scoped,
    )
    read_files = {row["path"] for row in scoped.values()}
    if len(read_files) > 5:
        out["warnings"] = [
            f"Task references {len(read_files)} files (recommended: 3-5 core files); consider narrowing anchors or splitting the task"
        ]
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ["locate", "build", "read", "review"]:
        p = sub.add_parser(name)
        if name != "review":
            p.add_argument("--repo", type=Path, required=True)
        if name != "locate":
            p.add_argument("--input", required=True)
        if name == "locate":
            p.add_argument("--files", nargs="+", required=True)
            p.add_argument("--term", required=True)
        if name == "build":
            p.add_argument("--parallel", action="store_true")
            p.add_argument("--output", type=Path, required=True)
        if name == "read":
            p.add_argument("--revision")
            p.add_argument("--task", required=True)
    a = parser.parse_args()
    try:
        root = None
        if a.action != "review":
            root = a.repo.resolve(strict=True)
            require(root.is_dir(), "Expected repo directory")
        if a.action == "locate":
            result = locate(root, a.files, a.term)
        else:
            data = (
                json.load(sys.stdin)
                if a.input == "-"
                else json.loads(Path(a.input).read_text(encoding="utf-8"))
            )
            if a.action == "build":
                require(
                    not a.output.resolve().is_relative_to(root),
                    "Keep packs outside the repository",
                )
                pack = build(root, data, a.parallel)
                with os.fdopen(
                    os.open(a.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                    "w",
                    encoding="utf-8",
                ) as f:
                    json.dump(pack, f, ensure_ascii=False)
                result = dict(
                    revision=pack["revision"],
                    base_commit=pack["base_commit"],
                    tasks=list(pack["tasks"]),
                )
            else:
                if a.action == "read" and a.revision is not None:
                    require(
                        data["revision"] == a.revision,
                        "Wrong pack revision for this attempt",
                    )
                result = extract(root, data, getattr(a, "task", None))
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        AttributeError,
        RuntimeError,
    ) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
