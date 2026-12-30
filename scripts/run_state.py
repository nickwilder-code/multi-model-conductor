#!/usr/bin/env python3
"""Transactional local ledger. Only the host can start or cancel real tasks."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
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
MAX_JSON_BYTES = 2 * 1024 * 1024

V3_ATTEMPT_COMMANDS = frozenset(
    {"bind", "block", "unblock", "complete", "fail", "verify", "reject", "settle"}
)
V3_NO_ATTEMPT_COMMANDS = frozenset({"add", "start", "invalidate"})

V3_ALL_OPT_FLAGS = (
    "plan",
    "config",
    "reserve",
    "actual",
    "host_id",
    "attempt",
    "findings",
    "confirmed",
    "major",
    "expected_seq",
    "revision",
    "event_id",
    "artifact",
    "evidence",
    "output",
)

V3_ALLOWED_FLAGS = {
    "init": frozenset({"plan", "config", "output"}),
    "resume": frozenset({"output"}),
    "next": frozenset(),
    "add": frozenset({"plan", "event_id", "expected_seq", "output"}),
    "start": frozenset({"reserve", "revision", "event_id", "expected_seq", "output"}),
    "bind": frozenset({"attempt", "host_id", "event_id", "expected_seq", "output"}),
    "block": frozenset({"attempt", "event_id", "expected_seq", "output"}),
    "unblock": frozenset({"attempt", "event_id", "expected_seq", "output"}),
    "complete": frozenset(
        {"attempt", "artifact", "actual", "event_id", "expected_seq", "output"}
    ),
    "fail": frozenset({"attempt", "actual", "event_id", "expected_seq", "output"}),
    "cancel": frozenset({"attempt", "actual", "event_id", "expected_seq", "output"}),
    "verify": frozenset(
        {
            "attempt",
            "artifact",
            "evidence",
            "findings",
            "confirmed",
            "major",
            "event_id",
            "expected_seq",
            "output",
        }
    ),
    "reject": frozenset(
        {"attempt", "findings", "confirmed", "major", "event_id", "expected_seq", "output"}
    ),
    "settle": frozenset({"attempt", "actual", "event_id", "expected_seq", "output"}),
    "invalidate": frozenset({"event_id", "expected_seq", "output"}),
}

V3_SUBDELEGATION_REASON = "unintegrated_nested_dispatch_disabled_in_v3_phase1"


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


def _no_duplicate_keys_hook(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _strict_json_loads(raw_text):
    if len(raw_text.encode("utf-8")) > MAX_JSON_BYTES:
        raise ValueError("JSON input exceeds 2 MiB limit")
    try:
        return json.loads(raw_text, object_pairs_hook=_no_duplicate_keys_hook)
    except RecursionError as exc:
        raise ValueError("JSON nesting too deep") from exc


def _read_regular_text_file(path_str):
    path = Path(path_str)
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("Expected regular file for JSON input")
    if st.st_size > MAX_JSON_BYTES:
        raise ValueError("JSON file exceeds 2 MiB limit")
    raw = path.read_bytes()
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("JSON file exceeds 2 MiB limit")
    return raw.decode("utf-8")


def _read_bounded_stdin_text():
    """Read at most MAX_JSON_BYTES bytes from stdin without blocking past the cap."""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is not None:
        chunks = []
        total = 0
        limit = MAX_JSON_BYTES + 1
        while total < limit:
            chunk = buf.read(limit - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > MAX_JSON_BYTES:
            raise ValueError("JSON input exceeds 2 MiB limit")
        return b"".join(chunks).decode("utf-8")
    text = sys.stdin.read(MAX_JSON_BYTES + 1)
    if len(text.encode("utf-8")) > MAX_JSON_BYTES:
        raise ValueError("JSON input exceeds 2 MiB limit")
    return text


def _parse_json_spec(raw, *, allow_file=False, strict=False, label="input"):
    if raw is None:
        raise ValueError(f"Missing --{label}")
    loader = _strict_json_loads if strict else json.loads
    if raw == "-":
        text = _read_bounded_stdin_text() if strict else sys.stdin.read()
        return loader(text)
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        return loader(raw)
    if allow_file:
        text = _read_regular_text_file(raw) if strict else Path(raw).read_text(encoding="utf-8")
        return loader(text)
    return loader(raw)


def _ledger_path():
    env_dir = os.getenv("CONDUCTOR_STATE_DIR")
    directory = (
        Path(env_dir).expanduser()
        if env_dir
        else Path.home() / ".local/state/multi-model-conductor"
    )
    return directory, directory / "ledger.sqlite3"


def _peek_is_v3(run_name):
    """Best-effort read-only check of whether an existing run uses Runtime V3.
    Used outside write transactions so V2 vs V3 stdin/CLI handling stays isolated."""
    if not isinstance(run_name, str):
        return False
    try:
        run_id = identifier(run_name)
    except ValueError:
        return False
    directory, path = _ledger_path()
    if directory.is_symlink() or path.is_symlink() or not path.is_file():
        return False
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        try:
            row = db.execute("SELECT data FROM runs WHERE id=?", (run_id,)).fetchone()
        finally:
            db.close()
        if not row:
            return False
        return _is_v3(json.loads(row[0]))
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return False


def _host_unknown(task):
    attempts = task.get("attempts", ())
    return (
        not attempts
        or not attempts[-1].get("host_id")
        or attempts[-1].get("host_state") == "unknown"
        or task.get("host_state") == "unknown"
    )


def _is_validly_verified_v3(task_id, task):
    return contracts.is_valid_stored_verification(task_id, task)


@contextmanager
def database():
    directory, path = _ledger_path()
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
    v3 = _is_v3(state)
    _cap, spent, held, unknown, unsettled, left_micro, by_role = _budget_totals(state)
    left = None if left_micro is None else left_micro / SCALE
    ready = [
        k
        for k, t in tasks.items()
        if t["status"] in ("pending", "failed")
        and len(t["attempts"]) <= limits["max_retries_per_task"]
        and all(
            _is_validly_verified_v3(d, tasks[d]) if v3 else tasks[d]["status"] == "verified"
            for d in t["depends_on"]
        )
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
        changed = []
        for tid in targets:
            t = state["tasks"][tid]
            if t["status"] in ("completed", "verified"):
                t["status"] = "stale"
                t["stale_at_seq"] = next_seq
                if t["attempts"]:
                    t["attempts"][-1]["invalidated_at_seq"] = next_seq
                changed.append(tid)
            elif t["status"] in ACTIVE:
                if t["attempts"] and not t["attempts"][-1].get("stale_input"):
                    changed.append(tid)
                if t["attempts"]:
                    t["attempts"][-1]["stale_input"] = True
                    t["attempts"][-1]["invalidated_at_seq"] = next_seq
        return {"invalidated": targets, "changed": changed}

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
        active_ids = [k for k, t in state["tasks"].items() if t["status"] in ACTIVE]
        unknown_active = [k for k in active_ids if _host_unknown(state["tasks"][k])]
        if unknown_active:
            raise ValueError(
                "Unknown active host state must be reconciled before starting new tasks: "
                + ", ".join(sorted(unknown_active))
            )
        corrupted_verified = [
            k
            for k, t in state["tasks"].items()
            if t["status"] == "verified" and not _is_validly_verified_v3(k, t)
        ]
        if corrupted_verified:
            raise ValueError(
                "Verified task lacks valid V3 evidence and must be reconciled: "
                + ", ".join(sorted(corrupted_verified))
            )
        if status not in ("pending", "failed", "stale"):
            raise ValueError("Not ready, already dispatched or invalid status: " + status)
        if len(attempts) > limits["max_retries_per_task"]:
            raise ValueError("Retries exhausted")
        if not all(
            _is_validly_verified_v3(d, state["tasks"][d]) for d in task["depends_on"]
        ):
            raise ValueError("Upstream dependencies not verified")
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
        task.pop("host_state", None)
        task["status"] = "running"
        return {}

    if cmd == "bind":
        _require_current_attempt(args, attempts)
        if status not in ACTIVE:
            raise ValueError("Invalid bind from " + status)
        attempt = attempts[-1]
        existing_host = attempt.get("host_id")
        is_explicit_unknown = (
            attempt.get("host_state") == "unknown"
            or task.get("host_state") == "unknown"
        )
        new_host = identifier(args.host_id)
        if existing_host:
            if not is_explicit_unknown or new_host != existing_host:
                raise ValueError("Invalid bind from " + status)
        attempt["host_id"] = new_host
        attempt.pop("host_state", None)
        task.pop("host_state", None)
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
        attempt.pop("host_state", None)
        task.pop("host_state", None)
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
        attempt.pop("host_state", None)
        task.pop("host_state", None)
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
            attempt.pop("host_state", None)
            task.pop("host_state", None)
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


def _enforce_v3_allowed_flags(args):
    allowed = V3_ALLOWED_FLAGS[args.command]
    for attr in V3_ALL_OPT_FLAGS:
        if attr not in allowed and getattr(args, attr, None) is not None:
            raise ValueError(
                f"V3 {args.command} does not accept --{attr.replace('_', '-')}"
            )


def _v3_event_payload(args, parsed_plan=None, parsed_evidence=None):
    cmd = args.command
    payload = {"command": cmd}
    if cmd == "add":
        payload["plan"] = parsed_plan
        return payload
    payload["task"] = args.task
    if cmd == "start":
        payload["reserve"] = money(args.reserve)
        payload["revision"] = args.revision
    elif cmd == "bind":
        payload["attempt"] = args.attempt
        payload["host_id"] = args.host_id
    elif cmd in ("block", "unblock"):
        payload["attempt"] = args.attempt
    elif cmd == "complete":
        payload["attempt"] = args.attempt
        payload["artifact"] = args.artifact
        payload["actual"] = money(args.actual)
    elif cmd in ("fail", "cancel"):
        payload["attempt"] = args.attempt
        payload["actual"] = money(args.actual)
    elif cmd == "verify":
        payload["attempt"] = args.attempt
        payload["artifact"] = args.artifact
        payload["evidence"] = parsed_evidence
        payload["findings"] = args.findings
        payload["confirmed"] = args.confirmed
        payload["major"] = args.major
    elif cmd == "reject":
        payload["attempt"] = args.attempt
        payload["findings"] = args.findings
        payload["confirmed"] = args.confirmed
        payload["major"] = args.major
    elif cmd == "settle":
        payload["attempt"] = args.attempt
        payload["actual"] = money(args.actual)
    elif cmd == "invalidate":
        pass
    return payload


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


def build_parser(*, allow_abbrev=False):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=allow_abbrev)
    parser.add_argument(
        "command",
        choices=(
            "init add resume next start bind block unblock "
            "complete verify reject fail cancel settle invalidate"
        ).split(),
    )
    parser.add_argument("run")
    parser.add_argument("task", nargs="?")
    parser.add_argument("--task-id")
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


def _retract_invalidated_samples(db, run, task_ids):
    for tid in task_ids:
        key = hashlib.sha256(json.dumps([run, tid]).encode()).hexdigest()
        db.execute("DELETE FROM samples WHERE id=?", (key,))


def execute_command(args):
    if args.task is not None and args.task_id is not None:
        raise ValueError("Specify task either positionally or via --task-id, not both")
    if args.task_id is not None:
        args.task = args.task_id

    run = identifier(args.run)

    if args.command == "init":
        if args.runtime_v3:
            if args.task is not None:
                raise ValueError("init does not accept a task argument")
            _enforce_v3_allowed_flags(args)
            cfg = config(args.config)
            plan = _parse_json_spec(args.plan, allow_file=False, strict=True, label="plan")
            state = dict(
                schema_version=3,
                seq=1,
                tasks={},
                limits=cfg["budget"],
                output=cfg["output"],
                subdelegation_authorized=False,
                subdelegation_reason=V3_SUBDELEGATION_REASON,
            )
            extend(state, plan)
            with database() as db:
                events.ensure_events(db)
                db.execute("INSERT INTO runs VALUES (?,?)", (run, json.dumps(state)))
                result = summary(state)
            return _format_output(result, args.output, True)

        # V2 init path (preserve exact baseline argument tolerance)
        _reject_v3_flags(args, "V3 flags require --runtime-v3 on init")
        cfg = config(args.config)
        plan = _parse_json_spec(args.plan, allow_file=False, strict=False, label="plan")
        state = dict(tasks={}, limits=cfg["budget"], output=cfg["output"])
        extend(state, plan)
        with database() as db:
            db.execute("INSERT INTO runs VALUES (?,?)", (run, json.dumps(state)))
            result = summary(state)
        return _format_output(result, args.output, False)

    if args.runtime_v3:
        raise ValueError("--runtime-v3 is only valid on init")

    # Pre-read stdin/files outside the DB transaction so I/O never holds SQLite locks.
    raw_plan = args.plan if args.command == "add" else None
    raw_evidence = args.evidence if args.command == "verify" else None
    v3_parsed_plan = None
    v3_parsed_evidence = None
    v2_parsed_plan = None
    if args.command == "add":
        if raw_plan is None:
            raise ValueError("Missing --plan")
        if raw_plan == "-":
            plan_text = (
                _read_bounded_stdin_text() if _peek_is_v3(run) else sys.stdin.read()
            )
        else:
            plan_text = raw_plan
    else:
        plan_text = None

    if args.command == "verify" and raw_evidence is not None:
        v3_parsed_evidence = _parse_json_spec(
            raw_evidence, allow_file=True, strict=True, label="evidence"
        )

    with database() as db:
        state = load(db, run)
        is_v3 = _is_v3(state)

        if args.command in ("next", "invalidate") and not is_v3:
            raise ValueError("Command requires a Runtime V3 run")

        if not is_v3:
            _reject_v3_flags(args, "V3 flags require a Runtime V3 run")
            if args.command == "add":
                v2_parsed_plan = json.loads(plan_text)
                extend(state, v2_parsed_plan)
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
        _enforce_v3_allowed_flags(args)

        if args.command == "resume":
            if args.task is not None:
                raise ValueError("resume does not accept a task argument")
            return _format_output(summary(state), args.output, True)

        if args.command == "next":
            if args.task is not None:
                raise ValueError("next does not accept a task argument")
            proposal = scheduler.propose(summary(state))
            proposal["subdelegation_authorized"] = state.get(
                "subdelegation_authorized", False
            )
            proposal["subdelegation_reason"] = state.get(
                "subdelegation_reason", V3_SUBDELEGATION_REASON
            )
            return proposal

        # V3 write command
        if args.command == "add":
            if args.task is not None:
                raise ValueError("add does not accept a task argument")
            v3_parsed_plan = _strict_json_loads(plan_text)
        elif args.task is None:
            raise ValueError(f"{args.command} requires a task ID")

        if args.event_id is None or args.expected_seq is None:
            raise ValueError("V3 write commands require --event-id and --expected-seq")
        if args.command in V3_ATTEMPT_COMMANDS and args.attempt is None:
            raise ValueError(f"V3 {args.command} requires --attempt")
        if args.command in V3_NO_ATTEMPT_COMMANDS and args.attempt is not None:
            raise ValueError(f"V3 {args.command} does not accept --attempt")
        if args.command == "complete" and args.artifact is None:
            raise ValueError("V3 complete requires --artifact")
        if args.command == "verify" and (
            args.artifact is None or v3_parsed_evidence is None
        ):
            raise ValueError("V3 verify requires --artifact and --evidence")

        events.ensure_events(db)
        payload = _v3_event_payload(args, v3_parsed_plan, v3_parsed_evidence)
        ev = events.check_event(
            db, run, args.event_id, payload, args.expected_seq, state["seq"]
        )
        extra = {}
        if ev["duplicate"]:
            extra = {"duplicate": True, "event_seq": ev["seq"]}
        else:
            if args.command == "add":
                extend(state, v3_parsed_plan)
            else:
                extra = change_v3(state, args, parsed_evidence=v3_parsed_evidence)
            state["seq"] += 1
            db.execute("UPDATE runs SET data=? WHERE id=?", (json.dumps(state), run))
            if args.command == "invalidate":
                _retract_invalidated_samples(db, run, extra["changed"])
            events.record_event(db, run, args.event_id, payload, state["seq"])
        result = _format_output(summary(state), args.output, True)
        result.update(extra)
        return result


SINGLETON_VALUE_OPTS = frozenset(
    {
        "--task-id",
        "--plan",
        "--config",
        "--reserve",
        "--actual",
        "--host-id",
        "--attempt",
        "--findings",
        "--confirmed",
        "--major",
        "--expected-seq",
        "--revision",
        "--event-id",
        "--artifact",
        "--evidence",
        "--output",
    }
)


def _parse_v3_cli_args(raw):
    filtered = []
    explicit_task_id = None
    seen_opts = set()
    i = 0
    while i < len(raw):
        tok = raw[i]
        if tok == "--":
            filtered.extend(raw[i:])
            break
        opt_name = tok.split("=", 1)[0] if tok.startswith("--") else None
        if opt_name in SINGLETON_VALUE_OPTS:
            if opt_name in seen_opts:
                raise ValueError(f"Duplicate option: {opt_name}")
            seen_opts.add(opt_name)
            if opt_name == "--task-id":
                if "=" in tok:
                    explicit_task_id = tok.split("=", 1)[1]
                    i += 1
                else:
                    if i + 1 >= len(raw):
                        raise ValueError("--task-id requires a value")
                    explicit_task_id = raw[i + 1]
                    i += 2
                continue
            if "=" in tok:
                filtered.append(tok)
                i += 1
            else:
                if i + 1 >= len(raw):
                    raise ValueError(f"{opt_name} requires a value")
                filtered.extend([tok, raw[i + 1]])
                i += 2
            continue
        if tok == "--runtime-v3":
            if tok in seen_opts:
                raise ValueError("Duplicate option: --runtime-v3")
            seen_opts.add(tok)
        filtered.append(tok)
        i += 1
    parser = build_parser(allow_abbrev=False)
    args = parser.parse_args(filtered)
    if explicit_task_id is not None:
        args.task_id = explicit_task_id
    return parser, args


def _needs_strict_v3_parsing(raw):
    for tok in raw:
        if tok == "--":
            break
        if tok in ("--runtime-v3", "--task-id") or tok.startswith("--task-id="):
            return True
        if tok in ("-h", "--help"):
            return False
    probe_parser = build_parser(allow_abbrev=True)
    try:
        probe, _extras = probe_parser.parse_known_args(raw)
    except SystemExit:
        return False
    if probe.command in ("next", "invalidate"):
        return True
    if probe.command == "init":
        return bool(probe.runtime_v3)
    return _peek_is_v3(probe.run)


def parse_cli_args(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    if _needs_strict_v3_parsing(raw):
        return _parse_v3_cli_args(raw)
    parser = build_parser(allow_abbrev=True)
    return parser, parser.parse_args(raw)


def main():
    parser = build_parser()
    try:
        parser, args = parse_cli_args()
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
