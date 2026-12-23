#!/usr/bin/env python3
"""Select the smallest viable workflow and emit a dependency plan without dispatch."""

import argparse
import json
from common import config, reviewer_count
from run_state import identifier, extend

STRATEGIES = (
    "direct",
    "explore_direct",
    "plan_execute",
    "explore_plan_execute",
    "parallel_execute",
    "independent_review",
)


def select(a, cfg):
    if not (
        1 <= a.difficulty <= 5
        and 0 <= a.readiness <= 1
        and 0 <= a.overlap <= 1
        and a.turns > 0
    ):
        raise ValueError("Invalid difficulty, readiness, overlap or turns")
    work = []
    for item in a.work:
        name, sep, role = item.partition(":")
        if not sep or role not in (
            "implementation",
            "backend",
            "frontend",
            "agent",
            "aesthetic",
        ):
            raise ValueError(
                "Use ID:implementation, ID:backend, ID:frontend, ID:agent or ID:aesthetic"
            )
        work.append((identifier(name), role))
    risk = a.risk or ("high" if a.difficulty >= 4 else "medium")
    high = risk in ("high", "critical")
    difficult = max(a.difficulty, 4 if high else 1)
    ready = a.readiness >= 0.8
    short = a.turns <= 5
    many = len(work) > 1
    limits = cfg["budget"]
    parallel = (
        many and a.isolated and a.overlap < 0.7 and limits["max_parallel_agents"] >= 2
    )
    explore = (
        not a.map_ready
        and not ready
        and (
            a.exploration == "high"
            or (a.exploration == "medium" and (a.turns > 15 or many))
        )
    )
    plan = not ready and (
        high or many or (not short and (difficult >= 3.5 or a.turns > 15))
    )
    reasons = []
    if a.intent == "review":
        strategy = "independent_review"
        if a.strategy not in ("auto", strategy):
            raise ValueError("Review-only intent forbids implementation")
    elif a.strategy != "auto":
        strategy = a.strategy
        reasons.append("explicit strategy")
    elif parallel:
        strategy = "parallel_execute"
    elif plan:
        strategy = "explore_plan_execute" if explore else "plan_execute"
    else:
        strategy = "explore_direct" if explore else "direct"
    if strategy == "parallel_execute" and not parallel:
        raise ValueError(
            "Parallel work requires independent scopes, isolation and available slots"
        )
    if strategy != "parallel_execute":
        explore = strategy in ("explore_direct", "explore_plan_execute")
        plan = strategy in ("plan_execute", "explore_plan_execute")
    readonly = strategy == "independent_review"
    if high and not ready and not plan and not readonly:
        raise ValueError("High risk requires a validated spec or a planning stage")
    if readonly:
        reasons.append("review only")
    else:
        if a.map_ready and not explore:
            reasons.append("reuse verified code map")
        if ready:
            reasons.append("reuse validated specification")
        if explore:
            reasons.append("isolate broad code search")
        if plan:
            reasons.append(
                "resolve uncertainty and fix shared contracts before implementation"
            )
        if many:
            reasons.append(
                "independent isolated writes"
                if strategy == "parallel_execute"
                else "serialize writes"
            )
        if not plan and not explore:
            reasons.append("avoid redundant handoff")
    tasks = []

    def add(key, role, level, deps):
        tasks.append(dict(id=key, role=role, difficulty=level, depends_on=list(deps)))

    deps = []
    if explore:
        add("explore", "explorer", min(3, difficult), [])
        deps = ["explore"]
    if plan:
        add("plan", "analysis", difficult, deps)
        deps = ["plan"]
    if high and not readonly:
        add("plan-review", "plan_review", difficult, deps)
        deps = ["plan-review"]
    if not readonly:
        outputs = []
        for key, role in work:
            add(key, role, difficult, deps)
            outputs.append(key)
            if strategy != "parallel_execute":
                deps = [key]
        deps = outputs
    count = reviewer_count(cfg["review"], risk)
    if readonly:
        count = max(1, count)
    for i in range(count):
        add(
            "review-" + str(i + 1), "review", max(4 if high else 3, difficult - 1), deps
        )
    extend(dict(tasks={}, limits=limits), tasks)
    return dict(
        strategy=strategy,
        risk=risk,
        reasons=reasons,
        reviewers=count,
        special_tests=risk == "critical",
        tasks=tasks,
        reuse_current_session=not readonly and not plan and len(work) == 1,
        estimates=dict(
            turns=a.turns,
            overlap=a.overlap,
            readiness=a.readiness,
            exploration=a.exploration,
        ),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--strategy", choices=("auto",) + STRATEGIES, default="auto")
    p.add_argument("--intent", choices=["implement", "review"], default="implement")
    p.add_argument("--work", nargs="+", default=["implement:implementation"])
    p.add_argument("--difficulty", type=float, default=3)
    p.add_argument("--risk", choices=["low", "medium", "high", "critical"])
    p.add_argument("--turns", type=int, default=8)
    p.add_argument("--overlap", type=float, default=0.5)
    p.add_argument("--readiness", type=float, default=0)
    p.add_argument("--exploration", choices=["low", "medium", "high"], default="medium")
    p.add_argument("--map-ready", action="store_true")
    p.add_argument("--isolated", action="store_true")
    p.add_argument("--ledger", action="store_true")
    p.add_argument("--config")
    args = p.parse_args()
    try:
        result = select(args, config(args.config))
        print(json.dumps(result["tasks"] if args.ledger else result, indent=2))
    except (ValueError, TypeError, OSError, KeyError) as exc:
        p.error(str(exc))
