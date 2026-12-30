"""Propose the next actions from an untrimmed Runtime V3 ledger summary."""

ACTIVE = ("running", "blocked")
STARTABLE = ("pending", "failed")


def _has_valid_v3_verification(task_id, task):
    attempts = task.get("attempts", ())
    if not attempts:
        return False
    latest = attempts[-1]
    if not isinstance(latest, dict):
        return False
    if latest.get("stale_input") or latest.get("invalidated_at_seq") is not None:
        return False
    ver = latest.get("verification")
    if not isinstance(ver, dict):
        return False
    recorded_artifact = latest.get("artifact")
    if not isinstance(recorded_artifact, str) or len(recorded_artifact) != 64:
        return False
    checks = ver.get("checks")
    if not isinstance(checks, list) or not checks:
        return False
    task_checks = task.get("checks")
    if isinstance(task_checks, list) and task_checks:
        if len(checks) != len(task_checks):
            return False
        if {c.get("id") for c in checks if isinstance(c, dict)} != set(task_checks):
            return False
    if any(
        not isinstance(c, dict)
        or set(c.keys()) != {"id", "result", "ref"}
        or c.get("result") != "pass"
        for c in checks
    ):
        return False
    return (
        ver.get("task") == task_id
        and ver.get("attempt") == len(attempts)
        and ver.get("artifact") == recorded_artifact
        and isinstance(ver.get("evidence_digest"), str)
        and len(ver.get("evidence_digest")) == 64
    )


def _is_verified(task_id, task, require_v3_evidence):
    if task.get("status") != "verified":
        return False
    if not require_v3_evidence:
        return True
    return _has_valid_v3_verification(task_id, task)


def _unverified_dependencies(task, tasks, require_v3_evidence=False):
    return [
        dependency
        for dependency in task.get("depends_on", ())
        if not _is_verified(dependency, tasks.get(dependency, {}), require_v3_evidence)
    ]


def _host_unknown(task):
    attempts = task.get("attempts", ())
    return (
        not attempts
        or not attempts[-1].get("host_id")
        or attempts[-1].get("host_state") == "unknown"
        or task.get("host_state") == "unknown"
    )


def _write_paths(task):
    return [path.rstrip("/").casefold() for path in task.get("writes", ())]


def _writes_conflict(paths, occupied):
    return any(
        path == other or path.startswith(other + "/") or other.startswith(path + "/")
        for path in paths
        for other in occupied
    )


def _action(kind, task, reason):
    return dict(kind=kind, task=task, reason=reason)


def _failure(tasks, max_retries, dispatches_left, slots, budget_reason, require_v3_evidence=False):
    details = []
    if budget_reason:
        details.append(budget_reason)
    if dispatches_left <= 0:
        details.append("dispatch_limit_reached")
    if slots == 0:
        details.append("concurrency_limit_reached")
    if not tasks:
        details.append("no_tasks")

    for task_id, task in sorted(tasks.items()):
        status = task.get("status")
        if _is_verified(task_id, task, require_v3_evidence):
            continue
        if status in (*STARTABLE, "stale"):
            if len(task.get("attempts", ())) > max_retries:
                details.append(f"{task_id}: retries_exhausted ({status})")
            dependencies = _unverified_dependencies(task, tasks, require_v3_evidence)
            if dependencies:
                details.append(
                    f"{task_id}: unverified_dependencies ({', '.join(sorted(dependencies))})"
                )
        else:
            details.append(f"{task_id}: {status or 'unknown_status'}")

    return dict(
        _action("report_failure", None, "no_schedulable_work"),
        details=details or ["inconsistent_or_deadlocked_task_state"],
    )


def propose(summary: dict) -> dict:
    """Return an ordered proposal without changing the ledger or dispatching work."""
    tasks = summary["tasks"]
    limits = summary["limits"]
    require_v3_evidence = summary.get("schema_version") == 3
    max_retries = limits.get("max_retries_per_task", 1)
    remaining_usd = summary.get("remaining_usd")
    ready_ids = summary.get("ready", ())
    verification_ids = summary.get("awaiting_verification", ())

    active = set(summary.get("reconcile", ()))
    active.update(task_id for task_id, task in tasks.items() if task.get("status") in ACTIVE)
    reconcile = sorted(active)
    unknown = {task_id for task_id in reconcile if _host_unknown(tasks.get(task_id, {}))}
    corrupted_verified = sorted(
        task_id
        for task_id, task in tasks.items()
        if require_v3_evidence
        and task.get("status") == "verified"
        and not _has_valid_v3_verification(task_id, task)
    )
    awaiting_verification = [
        task_id
        for task_id in sorted(set(verification_ids))
        if task_id not in tasks or tasks[task_id].get("status") == "completed"
    ]

    slots = max(0, limits["max_parallel_agents"] - len(reconcile))
    dispatches_left = limits["max_total_tasks"] - sum(
        len(task.get("attempts", ())) for task in tasks.values()
    )
    budget_reason = None
    if limits.get("max_cost_usd") is not None:
        if summary.get("overrun"):
            budget_reason = "strict_budget_overrun"
        elif remaining_usd is not None and remaining_usd <= 0:
            budget_reason = "strict_budget_exhausted"

    writes = {task_id: _write_paths(task) for task_id, task in tasks.items()}
    occupied = {path for task_id in reconcile for path in writes.get(task_id, ())}

    def eligible(task_id, statuses):
        task = tasks[task_id]
        return (
            task.get("status") in statuses
            and task_id not in active
            and len(task.get("attempts", ())) <= max_retries
            and not _unverified_dependencies(task, tasks, require_v3_evidence)
            and not _writes_conflict(writes[task_id], occupied)
        )

    # With a list-only snapshot, the supplied ready IDs are the available evidence.
    ready = [
        task_id
        for task_id in sorted(set(ready_ids))
        if not tasks or (task_id in tasks and eligible(task_id, STARTABLE))
    ]
    stale = [task_id for task_id in sorted(tasks) if eligible(task_id, ("stale",))]

    # Re-executions claim capacity and write scopes before normal starts.
    capacity = (
        0
        if unknown or corrupted_verified or budget_reason
        else min(slots, dispatches_left)
    )

    def select(candidates, kind, reason):
        nonlocal capacity
        selected = []
        for task_id in candidates:
            if capacity <= 0:
                break
            paths = writes.get(task_id, ())
            if not _writes_conflict(paths, occupied):
                selected.append(_action(kind, task_id, reason))
                occupied.update(paths)
                capacity -= 1
        return selected

    actions = [
        _action("reconcile_unknown", task_id, "host_state_unknown")
        for task_id in sorted(unknown)
    ]
    actions.extend(
        _action("reconcile_unknown", task_id, "verified_without_valid_evidence")
        for task_id in corrupted_verified
        if task_id not in unknown
    )
    actions.extend(select(stale, "reverify", "stale_inputs"))
    actions.extend(
        _action("verify", task_id, "awaiting_verification")
        for task_id in awaiting_verification
    )
    actions.extend(
        _action("resolve_block", task_id, "task_blocked")
        for task_id in reconcile
        if task_id not in unknown and tasks[task_id].get("status") == "blocked"
    )
    actions.extend(select(ready, "propose_start", "dependencies_verified"))

    if not actions:
        if any(tasks[task_id].get("status") == "running" for task_id in active - unknown):
            wait_action = _action("wait", None, "running_tasks_in_flight")
            if budget_reason:
                wait_action["details"] = [budget_reason]
            actions.append(wait_action)
        elif (
            tasks
            and all(
                _is_verified(task_id, task, require_v3_evidence)
                for task_id, task in tasks.items()
            )
            and not (reconcile or verification_ids or ready_ids)
        ):
            actions.append(_action("done", None, "all_tasks_verified"))
        else:
            actions.append(
                _failure(
                    tasks,
                    max_retries,
                    dispatches_left,
                    slots,
                    budget_reason,
                    require_v3_evidence,
                )
            )

    return dict(
        seq=summary["seq"],
        ready=ready,
        reconcile=reconcile,
        awaiting_verification=awaiting_verification,
        slots=slots,
        unknown_charges=summary.get("unknown_charges", 0),
        unsettled_reserves_usd=summary.get("unsettled_reserves_usd", 0.0),
        remaining_usd=remaining_usd,
        actions=actions,
    )
