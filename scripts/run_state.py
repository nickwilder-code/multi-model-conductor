#!/usr/bin/env python3
"""Transactional local ledger. Only the host can start or cancel real tasks."""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from graphlib import TopologicalSorter
from common import config

ACTIVE = ("running", "blocked")
SCALE = 1000000


def money(value):
    if value is None:
        return None
    x = Decimal(str(value))
    if not x.is_finite() or not 0 <= x <= 10**12 or x.as_tuple().exponent < -6:
        raise ValueError("Expected nonnegative USD, max six decimals")
    return int(x * SCALE)


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", value
    ):
        raise ValueError("Invalid opaque ID")
    return value


@contextmanager
def database():
    directory = Path.home() / ".local/state/multi-model-conductor"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("Refusing linked state directory")
    path = directory / "ledger.sqlite3"
    if path.is_symlink():
        raise ValueError("Refusing linked ledger")
    old = os.umask(0o077)
    try:
        db = sqlite3.connect(path, timeout=10)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, data TEXT NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS samples (id TEXT PRIMARY KEY, data TEXT NOT NULL)"
                )
                yield db
        finally:
            db.close()
    finally:
        os.umask(old)


def load(db, run):
    row = db.execute("SELECT data FROM runs WHERE id=?", (identifier(run),)).fetchone()
    if not row:
        raise ValueError("Unknown run")
    return json.loads(row[0])


def extend(state, plan):
    tasks = state["tasks"]
    limits = state["limits"]
    if not isinstance(plan, list) or not plan:
        raise ValueError("Expected a non-empty task list")
    for spec in plan:
        if not isinstance(spec, dict) or spec.keys() - {
            "id",
            "role",
            "model",
            "difficulty",
            "effort",
            "round",
            "depends_on",
        }:
            raise ValueError("Unsupported task metadata")
        key = identifier(spec["id"])
        if key in tasks:
            raise ValueError("Duplicate task")
        role = identifier(spec.get("role", "implementation"))
        level = spec.get("difficulty", 3)
        if type(level) not in (int, float) or not 1 <= level <= 5:
            raise ValueError("Invalid difficulty")
        rnd = spec.get("round", 1)
        if type(rnd) is not int or not 1 <= rnd <= limits["max_review_rounds"]:
            raise ValueError("Review round limit")
        deps = spec.get("depends_on", [])
        if not isinstance(deps, list):
            raise ValueError("Invalid dependencies")
        tasks[key] = dict(
            role=role,
            difficulty=level,
            round=rnd,
            depends_on=[identifier(d) for d in deps],
            model=identifier(spec.get("model", "unknown")),
            effort=identifier(spec.get("effort", "default")),
            status="pending",
            attempts=[],
        )
    if len(tasks) > limits["max_total_tasks"]:
        raise ValueError("Task limit")
    graph = {k: t["depends_on"] for k, t in tasks.items()}
    if set(TopologicalSorter(graph).static_order()) != set(tasks):
        raise ValueError("Unknown dependency")


def summary(state):
    tasks = state["tasks"]
    limits = state["limits"]
    cap = money(limits["max_cost_usd"])
    spent = held = unknown = unsettled = 0
    by_role = {}
    for t in tasks.values():
        for attempt in t["attempts"]:
            if "actual" not in attempt:
                held += attempt["reserve"] or 0
            elif attempt["actual"] is None:
                unknown += 1
                unsettled += attempt["reserve"] or 0
            else:
                spent += attempt["actual"]
                by_role[t["role"]] = by_role.get(t["role"], 0) + attempt["actual"]
    left = None if cap is None else (cap - held - spent - unsettled) / SCALE
    ready = [
        k
        for k, t in tasks.items()
        if t["status"] in ("pending", "failed")
        and len(t["attempts"]) <= limits["max_retries_per_task"]
        and all(tasks[d]["status"] == "verified" for d in t["depends_on"])
    ]
    return dict(
        **state,
        ready=ready,
        reconcile=[k for k, t in tasks.items() if t["status"] in ACTIVE],
        awaiting_verification=[
            k for k, t in tasks.items() if t["status"] == "completed"
        ],
        spent_usd=spent / SCALE,
        reserved_usd=held / SCALE,
        unknown_charges=unknown,
        unsettled_reserves_usd=unsettled / SCALE,
        remaining_usd=left,
        actual_by_role_usd={k: v / SCALE for k, v in by_role.items()},
    )


def change(state, args):
    task = state["tasks"][identifier(args.task)]
    status = task["status"]
    cmd = args.command
    attempts = task["attempts"]
    limits = state["limits"]
    if any(x is not None for x in (args.findings, args.confirmed, args.major)):
        if (
            cmd not in ("verify", "reject")
            or status != "completed"
            or task["role"] != "review"
        ):
            raise ValueError("Only report findings for completed reviews")
        if (
            args.confirmed is None
            or args.findings is None
            or not 0 <= (args.major or 0) <= args.confirmed <= args.findings
        ):
            raise ValueError("Require 0 <= major <= confirmed <= findings")
        attempts[-1].update(
            findings=args.findings, confirmed=args.confirmed, major=args.major or 0
        )
    if cmd == "settle":
        if (
            not args.attempt
            or not 1 <= args.attempt <= len(attempts)
            or args.actual is None
        ):
            raise ValueError("Specify --attempt (1-based) and --actual")
        attempt = attempts[args.attempt - 1]
        if "actual" not in attempt or attempt["actual"] is not None:
            raise ValueError("Only settle previously unknown charges")
        attempt["actual"] = money(args.actual)
        if attempt["reserve"] is not None and attempt["actual"] > attempt["reserve"]:
            state["overrun"] = True
    elif cmd == "start":
        snap = summary(state)
        if args.task not in snap["ready"]:
            raise ValueError("Not ready, already dispatched or retries exhausted")
        if len(snap["reconcile"]) >= limits["max_parallel_agents"]:
            raise ValueError("Concurrency limit")
        if (
            sum(len(t["attempts"]) for t in state["tasks"].values())
            >= limits["max_total_tasks"]
        ):
            raise ValueError("Dispatch limit")
        reserve = money(args.reserve)
        left = snap["remaining_usd"]
        if left is not None and (reserve is None or reserve > money(left)):
            raise ValueError("Missing enforceable bound or budget exhausted")
        if args.revision is not None and not re.fullmatch(
            "[a-f0-9]{64}", args.revision
        ):
            raise ValueError("Expected a context pack revision")
        attempts.append(
            dict(reserve=reserve, started=time.time(), revision=args.revision)
        )
        task["status"] = "running"
    elif cmd == "bind" and status in ACTIVE and "host_id" not in attempts[-1]:
        attempts[-1]["host_id"] = identifier(args.host_id)
    elif cmd == "block" and status == "running":
        task["status"] = "blocked"
    elif cmd == "unblock" and status == "blocked":
        task["status"] = "running"
    elif cmd in ("complete", "fail", "cancel") and status in ACTIVE:
        actual = money(args.actual)
        attempt = attempts[-1]
        attempt.update(
            actual=actual,
            seconds=round(max(0, time.time() - attempt["started"]), 3),
            outcome=cmd,
        )
        if (
            actual is not None
            and attempt["reserve"] is not None
            and actual > attempt["reserve"]
        ):
            state["overrun"] = True
        task["status"] = {
            "complete": "completed",
            "fail": "failed",
            "cancel": "cancelled",
        }[cmd]
    elif cmd == "verify" and status == "completed":
        task["status"] = "verified"
    elif cmd == "reject" and status == "completed":
        task["status"] = "failed"
    elif cmd == "cancel" and status in ("pending", "failed"):
        task["status"] = "cancelled"
    else:
        raise ValueError("Invalid transition from " + status)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices="init add resume start bind block unblock complete verify reject fail cancel settle".split(),
    )
    parser.add_argument("run")
    parser.add_argument("task", nargs="?")
    for key in ["plan", "config", "reserve", "actual", "host-id"]:
        parser.add_argument("--" + key)
    for metric in ("attempt", "findings", "confirmed", "major"):
        parser.add_argument("--" + metric, type=int)
    parser.add_argument("--revision")
    parser.add_argument("--output", choices=["compact", "normal", "verbose"])
    args = parser.parse_args()
    try:
        with database() as db:
            run = identifier(args.run)
            if args.command == "init":
                cfg = config(args.config)
                state = dict(tasks={}, limits=cfg["budget"], output=cfg["output"])
                db.execute("INSERT INTO runs VALUES (?,?)", (run, "{}"))
            else:
                state = load(db, run)
            if args.command in ("init", "add"):
                extend(
                    state,
                    json.loads(sys.stdin.read() if args.plan == "-" else args.plan),
                )
            elif args.command != "resume":
                if (
                    args.command == "start"
                    and state.get("overrun")
                    and state["limits"]["max_cost_usd"] is not None
                ):
                    raise ValueError("Provider exceeded bound, stop dispatch")
                change(state, args)
            if args.command != "resume":
                db.execute(
                    "UPDATE runs SET data=? WHERE id=?", (json.dumps(state), run)
                )
            result = summary(state)
        mode = args.output or result["output"]
        result["statuses"] = {k: t["status"] for k, t in result["tasks"].items()}
        if mode == "compact":
            del result["tasks"], result["limits"]
        elif mode == "normal":
            for task in result["tasks"].values():
                attempts = task.pop("attempts")
                task["attempt_count"] = len(attempts)
                task["revision"] = attempts[-1].get("revision") if attempts else None
                task["host_id"] = attempts[-1].get("host_id") if attempts else None
        print(json.dumps(result, indent=2))
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        KeyError,
        TypeError,
        InvalidOperation,
    ) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
