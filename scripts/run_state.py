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
from graphlib import TopologicalSorter
from pathlib import Path

from common import config
import contracts
import events
import scheduler

ACTIVE = ("running", "blocked")
SCALE = 1000000
SHA256_RE = re.compile(r"[0-9a-f]{64}")

V3_ATTEMPT_COMMANDS = frozenset(
    {"bind", "block", "unblock", "complete", "fail", "verify", "reject", "settle"}
)
V3_NO_ATTEMPT_COMMANDS = frozenset({"add", "start", "invalidate"})
V3_WRITE_FLAGS = (
    "event_id",
    "expected_seq",
    "plan",
    "reserve",
    "actual",
    "host_id",
    "attempt",
    "revision",
    "artifact",
    "evidence",
    "findings",
    "confirmed",
    "major",
)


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


def _is_v3(state):
    return state.get("schema_version") == 3


def _require_sha256(value, label):
    if not isinstance(value, str) or not SHA256_RE.fullmatch(value):
        raise ValueError(f"Expected 64-character lowercase hex SHA-256 for {label}")
    return value


def _parse_json_spec(raw, *, allow_file=False, label="input"):
    if raw is None:
        raise ValueError(f"Missing --{label}")
    if raw == "-":
        return json.loads(sys.stdin.read())
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        return json.loads(raw)
    if allow_file:
        return json.loads(Path(raw).read_text(encoding="utf-8"))
    return json.loads(raw)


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
    v3 = _is_v3(state)
    for spec in plan:
        if v3:
            order = contracts.validate_order(spec)
            key = order["id"]
            if key in tasks:
                raise ValueError("Duplicate task")
            if order["round"] > limits["max_review_rounds"]:
                raise ValueError("Review round limit")
            tasks[key] = dict(
                role=order["role"],
                difficulty=order["difficulty"],
                round=order["round"],
                depends_on=order["depends_on"],
                writes=order["writes"],
                checks=order["checks"],
                model=order["model"],
                effort=order["effort"],
                status="pending",
                attempts=[],
            )
        else:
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


def _budget_totals(state):
    tasks = state["tasks"]
    cap = money(state["limits"]["max_cost_usd"])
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
    left_micro = None if cap is None else (cap - held - spent - unsettled)
    return cap, spent, held, unknown, unsettled, left_micro, by_role


def summary(state):
    tasks = state["tasks"]
    limits = state["limits"]
    _cap, spent, held, unknown, unsettled, left_micro, by_role = _budget_totals(state)
    left = None if left_micro is None else left_micro / SCALE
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


def _apply_findings(cmd, status, task, attempts, args):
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


def change(state, args):
    """V2 state transition logic (preserved unchanged for V2 runs)."""
    task = state["tasks"][identifier(args.task)]
    status = task["status"]
    cmd = args.command
    attempts = task["attempts"]
    limits = state["limits"]
    _apply_findings(cmd, status, task, attempts, args)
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


def _require_current_attempt(args, attempts):
    if type(args.attempt) is not int or args.attempt < 1:
        raise ValueError("V3 command requires positive integer --attempt")
    if not attempts or args.attempt != len(attempts):
        raise ValueError(
            f"Attempt mismatch: expected current attempt {len(attempts)}, got {args.attempt}"
        )


def change_v3(state, args, parsed_evidence=None):
    """Runtime V3 strict state transition logic."""
    task_id = identifier(args.task)
    if task_id not in state["tasks"]:
        raise ValueError("Unknown task")
    task = state["tasks"][task_id]
    status = task["status"]
    cmd = args.command
    attempts = task["attempts"]
    limits = state["limits"]

    if cmd == "invalidate":
        if args.attempt is not None:
            raise ValueError("invalidate does not accept --attempt")
        targets = contracts.affected(state["tasks"], task_id)
        next_seq = state["seq"] + 1
        for tid in targets:
            t = state["tasks"][tid]
            if t["status"] in ("completed", "verified"):
                t["status"] = "stale"
                t["stale_at_seq"] = next_seq
                if t["attempts"]:
                    t["attempts"][-1]["invalidated_at_seq"] = next_seq
            elif t["status"] in ACTIVE:
                if t["attempts"]:
                    t["attempts"][-1]["stale_input"] = True
                    t["attempts"][-1]["invalidated_at_seq"] = next_seq
        return {"invalidated": targets}

    if cmd == "settle":
        if (
            type(args.attempt) is not int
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
        return {}

    if cmd == "start":
        if args.attempt is not None:
            raise ValueError("start does not accept --attempt")
        cap, _spent, _held, _unknown, _unsettled, left_micro, _by_role = _budget_totals(
            state
        )
        if state.get("overrun") and cap is not None:
            raise ValueError("Provider exceeded bound, stop dispatch")
        if status not in ("pending", "failed", "stale"):
            raise ValueError("Not ready, already dispatched or invalid status: " + status)
        if len(attempts) > limits["max_retries_per_task"]:
            raise ValueError("Retries exhausted")
        if not all(state["tasks"][d]["status"] == "verified" for d in task["depends_on"]):
            raise ValueError("Upstream dependencies not verified")
        active_ids = [k for k, t in state["tasks"].items() if t["status"] in ACTIVE]
        if len(active_ids) >= limits["max_parallel_agents"]:
            raise ValueError("Concurrency limit")
        for other_id in active_ids:
            if contracts.writes_conflict(task["writes"], state["tasks"][other_id]["writes"]):
                raise ValueError(f"Write path conflict with active task {other_id}")
        if (
            sum(len(t["attempts"]) for t in state["tasks"].values())
            >= limits["max_total_tasks"]
        ):
            raise ValueError("Dispatch limit")
        reserve = money(args.reserve)
        if cap is not None and (
            reserve is None or left_micro <= 0 or reserve > left_micro
        ):
            raise ValueError("Missing enforceable bound or budget exhausted")
        if args.revision is not None and not SHA256_RE.fullmatch(args.revision):
            raise ValueError("Expected a context pack revision")
        attempts.append(
            dict(reserve=reserve, started=time.time(), revision=args.revision)
        )
        task["status"] = "running"
        return {}

    if cmd == "bind":
        _require_current_attempt(args, attempts)
        if status not in ACTIVE or "host_id" in attempts[-1]:
            raise ValueError("Invalid bind from " + status)
        attempts[-1]["host_id"] = identifier(args.host_id)
        return {}

    if cmd == "block":
        _require_current_attempt(args, attempts)
        if status != "running":
            raise ValueError("Invalid transition from " + status)
        task["status"] = "blocked"
        return {}

    if cmd == "unblock":
        _require_current_attempt(args, attempts)
        if status != "blocked":
            raise ValueError("Invalid transition from " + status)
        task["status"] = "running"
        return {}

    if cmd == "complete":
        _require_current_attempt(args, attempts)
        if status not in ACTIVE:
            raise ValueError("Invalid transition from " + status)
        artifact = _require_sha256(args.artifact, "artifact")
        actual = money(args.actual)
        attempt = attempts[-1]
        attempt.update(
            actual=actual,
            seconds=round(max(0, time.time() - attempt["started"]), 3),
            outcome="complete",
            artifact=artifact,
        )
        if (
            actual is not None
            and attempt["reserve"] is not None
            and actual > attempt["reserve"]
        ):
            state["overrun"] = True
        task["status"] = "stale" if attempt.get("stale_input") else "completed"
        return {}

    if cmd == "fail":
        _require_current_attempt(args, attempts)
        if status not in ACTIVE:
            raise ValueError("Invalid transition from " + status)
        actual = money(args.actual)
        attempt = attempts[-1]
        attempt.update(
            actual=actual,
            seconds=round(max(0, time.time() - attempt["started"]), 3),
            outcome="fail",
        )
        if (
            actual is not None
            and attempt["reserve"] is not None
            and actual > attempt["reserve"]
        ):
            state["overrun"] = True
        task["status"] = "failed"
        return {}

    if cmd == "cancel":
        if status in ACTIVE:
            _require_current_attempt(args, attempts)
            actual = money(args.actual)
            attempt = attempts[-1]
            attempt.update(
                actual=actual,
                seconds=round(max(0, time.time() - attempt["started"]), 3),
                outcome="cancel",
            )
            if (
                actual is not None
                and attempt["reserve"] is not None
                and actual > attempt["reserve"]
            ):
                state["overrun"] = True
            task["status"] = "cancelled"
            return {}
        if status in ("pending", "failed", "stale"):
            if args.attempt is not None:
                if not attempts or args.attempt != len(attempts):
                    raise ValueError("Invalid --attempt for non-active cancel")
            if args.actual is not None:
                raise ValueError("Cannot pass --actual when cancelling inactive task")
            task["status"] = "cancelled"
            return {}
        raise ValueError("Invalid transition from " + status)

    if cmd == "verify":
        _require_current_attempt(args, attempts)
        if status != "completed":
            raise ValueError("Invalid transition from " + status)
        artifact = _require_sha256(args.artifact, "artifact")
        if parsed_evidence is None:
            raise ValueError("V3 verify requires --evidence")
        verification = contracts.validate_evidence(
            task, args.attempt, artifact, parsed_evidence, task_id=task_id
        )
        _apply_findings(cmd, status, task, attempts, args)
        attempts[-1]["verification"] = verification
        task["status"] = "verified"
        return {}

    if cmd == "reject":
        _require_current_attempt(args, attempts)
        if status != "completed":
            raise ValueError("Invalid transition from " + status)
        _apply_findings(cmd, status, task, attempts, args)
        task["status"] = "failed"
        return {}

    raise ValueError("Unsupported command: " + cmd)


def _reject_v3_flags(args, message):
    if any(
        getattr(args, attr, None) is not None
        for attr in ("event_id", "expected_seq", "artifact", "evidence")
    ):
        raise ValueError(message)


def _reject_write_flags(args, command):
    for attr in V3_WRITE_FLAGS:
        if getattr(args, attr, None) is not None:
            raise ValueError(f"{command} is read-only and does not accept --{attr.replace('_', '-')}")


def _v3_event_payload(args, parsed_plan=None, parsed_evidence=None):
    return {
        "command": args.command,
        "task": args.task,
        "attempt": args.attempt,
        "reserve": money(args.reserve),
        "actual": money(args.actual),
        "host_id": args.host_id,
        "revision": args.revision,
        "artifact": args.artifact,
        "plan": parsed_plan,
        "evidence": parsed_evidence,
        "findings": args.findings,
        "confirmed": args.confirmed,
        "major": args.major,
    }


def _format_output(result, output_arg, is_v3):
    mode = output_arg or result["output"]
    result["statuses"] = {k: t["status"] for k, t in result["tasks"].items()}
    if mode == "compact":
        del result["tasks"], result["limits"]
    elif mode == "normal":
        for task in result["tasks"].values():
            attempts = task.pop("attempts")
            task["attempt_count"] = len(attempts)
            task["revision"] = attempts[-1].get("revision") if attempts else None
            task["host_id"] = attempts[-1].get("host_id") if attempts else None
            if is_v3:
                task["artifact"] = attempts[-1].get("artifact") if attempts else None
                task["stale_input"] = (
                    bool(attempts[-1].get("stale_input", False)) if attempts else False
                )
    return result


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "init add resume next start bind block unblock "
            "complete verify reject fail cancel settle invalidate"
        ).split(),
    )
    parser.add_argument("run")
    parser.add_argument("task", nargs="?")
    for key in ["plan", "config", "reserve", "actual", "host-id"]:
        parser.add_argument("--" + key)
    for metric in ("attempt", "findings", "confirmed", "major", "expected-seq"):
        parser.add_argument("--" + metric, type=int)
    parser.add_argument("--revision")
    parser.add_argument("--runtime-v3", action="store_true")
    parser.add_argument("--event-id")
    parser.add_argument("--artifact")
    parser.add_argument("--evidence")
    parser.add_argument("--output", choices=["compact", "normal", "verbose"])
    return parser


def execute_command(args):
    run = identifier(args.run)

    if args.command == "init":
        if args.task is not None:
            raise ValueError("init does not accept a task argument")
        _reject_v3_flags(args, "init does not accept --event-id, --expected-seq, --artifact or --evidence")
        if args.attempt is not None:
            raise ValueError("init does not accept --attempt")
        cfg = config(args.config)
        plan = _parse_json_spec(args.plan, allow_file=False, label="plan")
        if args.runtime_v3:
            state = dict(
                schema_version=3,
                seq=1,
                tasks={},
                limits=cfg["budget"],
                output=cfg["output"],
                subdelegation=dict(
                    authorized=False,
                    ledger_integrated=False,
                    reason="nested_dispatch_not_integrated_with_ledger",
                ),
            )
        else:
            state = dict(tasks={}, limits=cfg["budget"], output=cfg["output"])
        extend(state, plan)
        with database() as db:
            if args.runtime_v3:
                events.ensure_events(db)
            db.execute("INSERT INTO runs VALUES (?,?)", (run, json.dumps(state)))
            result = summary(state)
        return _format_output(result, args.output, bool(args.runtime_v3))

    if args.runtime_v3:
        raise ValueError("--runtime-v3 is only valid on init")

    parsed_plan = None
    parsed_evidence = None
    if args.command == "add":
        if args.task is not None:
            raise ValueError("add does not accept a task argument")
        parsed_plan = _parse_json_spec(args.plan, allow_file=False, label="plan")
    elif args.command == "verify" and args.evidence is not None:
        parsed_evidence = _parse_json_spec(args.evidence, allow_file=True, label="evidence")

    with database() as db:
        state = load(db, run)
        is_v3 = _is_v3(state)

        if args.command in ("next", "invalidate") and not is_v3:
            raise ValueError("Command requires a Runtime V3 run")

        if not is_v3:
            _reject_v3_flags(args, "V3 flags require a Runtime V3 run")
            if args.command == "add":
                extend(state, parsed_plan)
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
            return _format_output(summary(state), args.output, False)

        # Runtime V3 path
        if args.command == "resume":
            if args.task is not None:
                raise ValueError("resume does not accept a task argument")
            _reject_write_flags(args, "resume")
            return _format_output(summary(state), args.output, True)

        if args.command == "next":
            if args.task is not None:
                raise ValueError("next does not accept a task argument")
            _reject_write_flags(args, "next")
            proposal = scheduler.propose(summary(state))
            proposal["subdelegation"] = dict(state.get("subdelegation", {}))
            return proposal

        # V3 write command
        if args.command != "add" and args.task is None:
            raise ValueError(f"{args.command} requires a task ID")
        if args.event_id is None or args.expected_seq is None:
            raise ValueError("V3 write commands require --event-id and --expected-seq")
        if args.command in V3_ATTEMPT_COMMANDS and args.attempt is None:
            raise ValueError(f"V3 {args.command} requires --attempt")
        if args.command in V3_NO_ATTEMPT_COMMANDS and args.attempt is not None:
            raise ValueError(f"V3 {args.command} does not accept --attempt")
        if args.command == "complete" and args.artifact is None:
            raise ValueError("V3 complete requires --artifact")
        if args.command == "verify" and (args.artifact is None or parsed_evidence is None):
            raise ValueError("V3 verify requires --artifact and --evidence")

        events.ensure_events(db)
        payload = _v3_event_payload(args, parsed_plan, parsed_evidence)
        ev = events.check_event(
            db, run, args.event_id, payload, args.expected_seq, state["seq"]
        )
        extra = {}
        if ev["duplicate"]:
            extra = {"duplicate": True, "event_seq": ev["seq"]}
        else:
            if args.command == "add":
                extend(state, parsed_plan)
            else:
                extra = change_v3(state, args, parsed_evidence=parsed_evidence)
            state["seq"] += 1
            db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(state), run))
            events.record_event(db, run, args.event_id, payload, state["seq"])
        result = _format_output(summary(state), args.output, True)
        result.update(extra)
        return result


def main():
    parser = build_parser()
    args = parser.parse_args()
    try:
        result = execute_command(args)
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
