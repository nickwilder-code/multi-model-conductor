#!/usr/bin/env python3
"""Rank available host routes. This command never dispatches tasks."""

import argparse
from bisect import bisect_left, bisect_right
import json
import math
from pathlib import Path
import time

import arena_scores as arena
import modeldial_scores as dial
from common import (
    reviewer_count,
    ROOT,
    canon_id,
    config,
    extract_effort_options,
    load_capabilities,
)

MODES = ("auto", "quality", "economy", "fast", "custom")
DEFAULT = dict(backend=30, knowledge=25, frontend=15, aesthetic=15, maintainability=15)
ROLES = {
    "explorer": dict(knowledge=45, agent=35, backend=20),
    "review": dict(maintainability=50, knowledge=30, backend=20),
    "analysis": dict(knowledge=70, backend=30),
    "frontend": dict(frontend=70, aesthetic=30),
    "architecture": dict(knowledge=50, maintainability=50),
    "backend": dict(backend=80, agent=20),
    "aesthetic": dict(aesthetic=80, frontend=20),
    "agent": dict(agent=80, backend=20),
}
ROLES["plan_review"] = ROLES["review"]
ROLES["plan_finalization"] = ROLES["architecture"]


def interpolate(table, level):
    i = int(level) - 1
    return table[i] + (level - i - 1) * (table[min(i + 1, 4)] - table[i])


def weights(args):
    raw = (
        json.loads(args.goal_weights)
        if args.goal_weights
        else ROLES.get(args.role, DEFAULT).copy()
    )
    if not isinstance(raw, dict) or raw.keys() - set(DEFAULT) - {
        "reasoning",
        "agent",
        "cost",
        "speed",
    }:
        raise ValueError("Unknown goal axis")
    if any(
        type(x) not in (int, float) or not math.isfinite(x) or x < 0
        for x in raw.values()
    ):
        raise ValueError("Weights must be finite and non-negative")
    if "reasoning" in raw:
        raw["knowledge"] = raw.get("knowledge", 0) + raw.pop("reasoning")
    cost = raw.pop("cost", interpolate([0.50, 0.35, 0.20, 0.08, 0], args.difficulty))
    speed = raw.pop("speed", interpolate([0.15, 0.15, 0.10, 0.05, 0], args.difficulty))
    if args.cost_weight is not None:
        cost = args.cost_weight
    if not 0 <= cost <= 0.8 or cost + speed > 1 or not 0 < sum(raw.values()) < math.inf:
        raise ValueError("Invalid cost, speed or capability weights")
    return {k: v / sum(raw.values()) for k, v in raw.items() if v}, cost, speed


def cached(path, ttl):
    file = Path(path)
    age = max(0, time.time() - file.stat().st_mtime)
    return json.loads(file.read_text()), ("stale-cache" if age > ttl else "cache")


def read_source(name, args):
    is_arena = name == "arena"
    path = arena.ARENA_CACHE if is_arena else dial.OVERVIEW_CACHE
    if args.offline:
        snapshot, status = cached(path, args.ttl)
    else:
        fetch = arena.load_arena_snapshot if is_arena else dial.load_overview
        snapshot, status = fetch(args.ttl, args.refresh)
    data = (
        arena.build_arena_index(snapshot)
        if is_arena
        else dial.build_adopted_records(snapshot, {})
    )
    records = {}
    for model, bucket in data["by_canon"].items():
        for row in bucket["efforts_list" if is_arena else "efforts"]:
            entry = dict(row)
            if is_arena:
                # Require direct board evidence for each proxy.
                for axis, boards in dict(
                    backend=["coding", "agent"],
                    knowledge=["hard_prompts", "overall", "coding"],
                    frontend=["webdev"],
                    aesthetic=["webdev"],
                    maintainability=["coding", "hard_prompts", "agent"],
                ).items():
                    if not set(boards).intersection(row["boards"]):
                        entry[axis] = None
            effort = (row.get("raw_effort") or row["effort"] or "default").lower()
            records[model, effort] = entry
    if not records:
        raise ValueError("Empty benchmark")
    stale = status.startswith("stale")
    age = max(0, time.time() - Path(path).stat().st_mtime) if stale else 0
    return records, dict(
        status=status.split(" (")[0],
        published=data.get("published_at"),
        freshness=round(1 / (1 + age / 86400), 3),
    )


def percentile(values, value):
    if len(values) < 2 or values[0] == values[-1]:
        return 50
    return (
        100
        * (bisect_left(values, value) + bisect_right(values, value) - 1)
        / (2 * (len(values) - 1))
    )


def prepare(records, axes):
    for key in [*axes, "elapsed_min", "cost_usd"]:
        values = sorted(r[key] for r in records.values() if r.get(key) is not None)
        if any(not math.isfinite(x) or x < 0 for x in values):
            raise ValueError("Invalid benchmark metrics")
        for row in records.values():
            if row.get(key) is not None:
                row.setdefault("percentiles", {})[key] = percentile(values, row[key])


def targets(args, cfg):
    if args.model:
        return [
            dict(model=args.model, effort=args.effort, provider=args.provider)
        ], False
    if args.effort or args.provider:
        raise ValueError("Use --model with --effort or --provider")
    if args.mode != "custom":
        return [], False
    preset = args.preset or cfg["preset"]
    if not preset:
        raise ValueError("Custom mode requires --preset")
    path = Path(preset).expanduser()
    if path.suffix != ".json":
        if path.name != preset:
            raise ValueError("Use a preset name or JSON file")
        path = ROOT / "presets" / (preset + ".json")
    data = json.loads(path.read_text())
    stage = data["stages"].get(args.role, [])
    if isinstance(stage, dict):
        stage = [stage]
    selected = [
        x
        for x in stage
        if x.get("difficulty_min", 1)
        <= args.difficulty
        < x.get("difficulty_max_exclusive", 6)
    ]
    if any(not x.get("model") for x in selected):
        raise ValueError("Missing preset model")
    return selected, data.get("fallback") == "auto"


def host_routes(caps, excluded):
    for p in caps["providers"]:
        for m in p["models"]:
            key, options = extract_effort_options(m)
            route = dict(
                providerInstanceId=p["providerInstanceId"],
                providerName=p.get("displayName"),
                model=m["id"],
                modelLabel=m.get("label") or m["id"],
                optionKey=key,
            )
            if any(x.get("canRunChildTask", True) is not True for x in (p, m)):
                excluded.append(dict(**route, reason="disabled"))
                continue
            yield route, options


def evaluate(route, effort, rows, ctx):
    axes, cost, speed = ctx["weights"]
    scores = {}
    for name, row in rows.items():
        if row["overall"] < ctx["floor"][name]:
            return None
        for axis in axes:
            if axis in row.get("percentiles", {}):
                scores.setdefault(axis, {})[name] = row["percentiles"][axis]
    if not scores:
        return None
    share = ctx["share"]

    def blend(vals):
        if len(vals) == 1:
            return next(iter(vals.values()))
        return vals["arena"] * share + vals["modeldial"] * (1 - share)

    coverage = sum(axes[k] for k in scores)
    quality = sum(axes[k] * blend(v) for k, v in scores.items()) / coverage
    price_source = next(
        (
            s
            for s in ["modeldial", "arena"]
            if rows.get(s, {}).get("cost_usd") is not None
        ),
        None,
    )
    price = rows.get(price_source, {}).get("cost_usd")
    elapsed = rows.get("modeldial", {}).get("elapsed_min")
    components = [(quality, 1 - cost - speed)]
    if price is not None:
        components.append((100 - rows[price_source]["percentiles"]["cost_usd"], cost))
    if elapsed is not None:
        components.append(
            (100 - rows["modeldial"]["percentiles"]["elapsed_min"], speed)
        )
    total = sum(w for _, w in components)
    score = sum(v * w for v, w in components) / total if total else quality
    confidence = sum(axes[k] * (1 if len(v) == 2 else 0.85) for k, v in scores.items())
    confidence *= min(ctx["sources"][s]["freshness"] for s in rows)
    if effort is None and any(r["effort"] != "default" for r in rows.values()):
        confidence *= 0.6
    return dict(
        route,
        effort=effort,
        sources=list(rows),
        quality=round(quality, 3),
        score=round(score, 3),
        confidence=round(confidence, 3),
        coverage=round(coverage, 3),
        price_source=price_source,
        reference_usd=price,
        elapsed_min=elapsed,
        reason=["passed quality floors", "measured axes: " + ", ".join(scores)],
    )


def recommend(args, cfg):
    axes, cost, speed = weights(args)
    wanted, fallback = targets(args, cfg)
    excluded = []
    routes = list(host_routes(load_capabilities(args), excluded))
    result = dict(
        mode=args.mode,
        role=args.role,
        difficulty=args.difficulty,
        recommended=None,
        alternatives=[],
        excluded=excluded,
        sources={},
        warnings=[],
    )
    if wanted or args.mode == "custom":
        selected = []
        for target in wanted:
            for route, options in routes:
                if (
                    target.get("provider")
                    and target["provider"] != route["providerInstanceId"]
                ):
                    continue
                if target["model"] != route["model"] and (
                    args.model or canon_id(target["model"]) != canon_id(route["model"])
                ):
                    continue
                effort = target.get("effort")
                if effort is not None and effort not in options:
                    continue
                selected.append(
                    dict(
                        route,
                        effort=effort,
                        reason=["explicit" if args.model else "preset"],
                        sources=[],
                        confidence=None,
                        score=None,
                    )
                )
                break
        if selected and len(selected) == len(wanted):
            result.update(recommended=selected[0], panel=selected)
            return result
        result["warnings"].append(
            "Model, provider or effort unavailable for requested stage"
        )
        if not fallback:
            return result
        result["mode"] = "auto"
        result["warnings"].append("Preset explicitly permits auto fallback")
    mode = result["mode"]
    if mode != "auto":
        cost = speed = 0
    tables = {}
    for source in args.sources:
        try:
            rows, meta = read_source(source, args)
            prepare(rows, axes)
            tables[source] = rows
            result["sources"][source] = meta
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RuntimeError,
            IndexError,
            OverflowError,
        ) as exc:
            result["warnings"].append(source + " unavailable: " + type(exc).__name__)
    floor = dict(
        arena=interpolate([40, 50, 60, 70, 80], args.difficulty),
        modeldial=interpolate([30, 40, 50, 58, 65], args.difficulty),
    )
    result.update(floors=floor, weights=dict(axes=axes, cost=cost, speed=speed))
    ctx = dict(
        weights=(axes, cost, speed),
        floor=floor,
        sources=result["sources"],
        share=cfg["arena_share"][args.role],
    )
    ranked = []
    for route, options in routes:
        cid = canon_id(route["model"])
        known = sorted({e for table in tables.values() for m, e in table if m == cid})
        if not known:
            excluded.append(dict(route, reason="unbenchmarked"))
            continue
        pool = (
            options
            if route["optionKey"]
            else (["default"] if "default" in known else known)
        )
        if not any(e.lower() in known for e in pool):
            excluded.append(dict(route, reason="no benchmark for supported efforts"))
            continue
        candidates = []
        for e in pool:
            rows = {
                name: t[cid, e.lower()]
                for name, t in tables.items()
                if (cid, e.lower()) in t
            }
            if not rows:
                continue
            item = evaluate(route, e if route["optionKey"] else None, rows, ctx)
            if item:
                item["benchmark_effort"] = e
                candidates.append(item)
        if not candidates:
            excluded.append(dict(route, reason="insufficient evidence or below floor"))
        elif not route["optionKey"]:
            # Unknown host settings cannot be assumed to match the best tier.
            if len(candidates) == len(pool):
                ranked.append(min(candidates, key=lambda x: x["quality"]))
            else:
                excluded.append(dict(route, reason="unverified default effort"))
        else:
            ranked.extend(candidates)

    def order(row):
        tie = (
            -row["score"],
            -row["quality"],
            -row["confidence"],
            row["model"],
            row["providerInstanceId"],
            row["effort"] or "",
        )
        if mode == "economy":
            return (
                row["price_source"] is None,
                row["price_source"] != "modeldial",
                row["reference_usd"],
                *tie,
            )
        if mode == "fast":
            return (row["elapsed_min"] is None, row["elapsed_min"], *tie)
        return tie

    if cfg["history"]["enabled"] and ranked:
        from history import personalize

        personalize(ranked, args.role, args.difficulty)
    ranked.sort(key=order)
    if ranked:
        result.update(recommended=ranked[0], alternatives=ranked[1:])
        if (
            mode in ("economy", "fast")
            and ranked[0]["reference_usd" if mode == "economy" else "elapsed_min"]
            is None
        ):
            result["warnings"].append("Requested metric unknown; ranked by quality")
    return result


def review_panel(result, args, policy):
    risk = args.risk or (
        "high" if args.difficulty >= 4 or result.get("panel") else "medium"
    )
    count = reviewer_count(policy, risk)
    if (args.model or result.get("panel")) and not count:
        count = 1
    pool = result.get("panel") or (
        [result["recommended"]] + result["alternatives"]
        if result["recommended"]
        else []
    )
    panel = []
    used = set()
    families = set()
    author = canon_id(args.author or "")

    def family(model):
        return next(
            (
                x
                for x in (
                    "gpt",
                    "gemini",
                    "claude",
                    "deepseek",
                    "qwen",
                    "grok",
                    "kimi",
                    "glm",
                )
                if model.startswith(x)
            ),
            "claude" if model.startswith("haiku") else model,
        )

    while len(panel) < count:
        choices = []
        for i, row in enumerate(pool):
            model = canon_id(row["model"])
            if model in used:
                continue
            choices.append(
                (
                    policy["avoid_author_model"] and model == author,
                    policy["prefer_cross_family"] and family(model) in families,
                    i,
                    model,
                )
            )
        if not choices:
            break
        _, _, i, model = min(choices)
        used.add(model)
        families.add(family(model))
        panel.append(pool[i])
    result.update(
        panel=panel,
        review=dict(
            risk=risk,
            required=count,
            missing=count - len(panel),
            special_tests=risk == "critical",
        ),
    )
    if len(panel) < count:
        result["warnings"].append("Insufficient distinct reviewers")
    if author in used:
        result["warnings"].append(
            "Author model included; disclose reduced independence"
        )
    result["recommended"] = panel[0] if panel else None


def main(single=None):
    p = argparse.ArgumentParser(description=__doc__)
    if single:
        p.add_argument("cmd", choices=["top", "match"])
        p.add_argument("--limit", type=int, default=20)
        p.add_argument("--board", choices=list(arena.BOARDS), default="coding")
    inputs = p.add_mutually_exclusive_group()
    for key in ["models", "caps-file", "caps-json"]:
        inputs.add_argument("--" + key)
    for key in ["config", "model", "provider", "effort", "preset", "goal-weights"]:
        p.add_argument("--" + key)
    p.add_argument("--risk", choices=["low", "medium", "high", "critical"])
    p.add_argument("--author")
    p.add_argument("--mode", choices=MODES)
    p.add_argument("--role", default="implementation")
    p.add_argument("--difficulty", type=float, default=3)
    p.add_argument("--cost-weight", type=float)
    p.add_argument("--format", choices=["json", "md"], default="json")
    p.add_argument("--ttl", type=int, default=21600)
    p.add_argument("--refresh", action="store_true")
    p.add_argument("--offline", action="store_true")
    args = p.parse_args()
    try:
        cfg = config(args.config)
        args.sources = [single] if single else ["arena", "modeldial"]
        if (
            args.role == "explorer"
            and not args.mode
            and not args.preset
            and cfg["mode"] == "auto"
        ):
            args.mode = "economy"
        args.mode = args.mode or ("custom" if args.preset else cfg["mode"])
        args.offline = args.offline or not cfg["privacy"]["allow_remote_benchmarks"]
        if (
            args.mode not in MODES
            or args.role not in cfg["arena_share"]
            or not 1 <= args.difficulty <= 5
        ):
            raise ValueError("Invalid mode, role or difficulty (1..5)")
        if args.role == "review":
            args.difficulty = max(
                args.difficulty, 4 if args.risk in ("high", "critical") else 3
            )
        if args.offline and args.refresh:
            raise ValueError("Cannot refresh offline")
        if single and args.cmd == "top":
            return (arena if single == "arena" else dial).cmd_top(args)
        if (
            args.role == "review"
            and args.risk == "low"
            and cfg["review"]["strategy"] == "adaptive"
            and cfg["review"]["min_reviewers"] == 0
            and not (args.model or args.mode == "custom")
        ):
            result = dict(
                recommended=None,
                alternatives=[],
                warnings=[],
                excluded=[],
                mode=args.mode,
                role=args.role,
            )
        else:
            result = recommend(args, cfg)
        if args.role == "review":
            review_panel(result, args, cfg["review"])
        if args.format == "md":
            if "review" in result:
                print("Review:", result["review"])
            for row in result.get(
                "panel", [result["recommended"], *result["alternatives"]]
            ):
                if row:
                    print(
                        "-",
                        row["providerName"],
                        row["modelLabel"],
                        row["effort"] or "default",
                        row["score"],
                    )
            for row in result["excluded"]:
                print("-", row["modelLabel"], row["reason"])
            for warning in result["warnings"]:
                print("-", warning)
        else:
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    except (
        OSError,
        TypeError,
        KeyError,
        ValueError,
        RuntimeError,
        AttributeError,
        OverflowError,
    ) as exc:
        p.error(str(exc))


if __name__ == "__main__":
    main()
