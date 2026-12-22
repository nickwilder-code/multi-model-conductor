#!/usr/bin/env python3
"""Public modeldial scores. match uses the unified routing engine."""

from __future__ import annotations
from common import canon_id
import argparse
import json
import os
import re
import time
import urllib.request
from typing import Any

OVERVIEW_URL = "https://modeldial.com/data/overview.json"
LEADERBOARD_URL = "https://modeldial.com/leaderboard/coding?axis=overall"
CACHE_DIR = os.path.expanduser("~/.cache/multi-model-conductor")
OVERVIEW_CACHE = os.path.join(CACHE_DIR, "modeldial_overview.json")
RANKS_CACHE = os.path.join(CACHE_DIR, "modeldial_ranks.json")
DEFAULT_TTL = 21600  # 6 hours


def fetch_url(url: str, timeout: int = 15) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "multi-model-conductor/1.0 (+https://modeldial.com/agent)"
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def load_overview(
    ttl: int = DEFAULT_TTL, refresh: bool = False
) -> tuple[dict[str, Any], str]:
    os.makedirs(CACHE_DIR, exist_ok=True)
    now = time.time()
    if not refresh and os.path.exists(OVERVIEW_CACHE):
        age = now - os.path.getmtime(OVERVIEW_CACHE)
        if age <= ttl:
            with open(OVERVIEW_CACHE, "r", encoding="utf-8") as f:
                return json.load(f), f"cache ({int(age)}s old)"
    try:
        raw = fetch_url(OVERVIEW_URL)
        data = json.loads(raw.decode("utf-8"))
        with open(OVERVIEW_CACHE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return data, "live"
    except Exception as exc:
        if os.path.exists(OVERVIEW_CACHE):
            with open(OVERVIEW_CACHE, "r", encoding="utf-8") as f:
                return json.load(f), f"stale-cache (fetch failed: {exc})"
        raise RuntimeError(
            f"Failed to fetch ModelDial overview.json and no cache available: {exc}"
        )


def load_official_ranks(
    ttl: int = DEFAULT_TTL, refresh: bool = False
) -> dict[str, int]:
    os.makedirs(CACHE_DIR, exist_ok=True)
    now = time.time()
    if not refresh and os.path.exists(RANKS_CACHE):
        age = now - os.path.getmtime(RANKS_CACHE)
        if age <= ttl:
            with open(RANKS_CACHE, "r", encoding="utf-8") as f:
                return json.load(f)
    try:
        raw = fetch_url(LEADERBOARD_URL).decode("utf-8", errors="replace")
        ranks: dict[str, int] = {}
        for idx, m in enumerate(
            re.finditer(r'<tr\b[^>]*data-model="([^"]+)"[^>]*class="model-row', raw), 1
        ):
            ranks[m.group(1)] = idx
        if not ranks:
            for idx, m in enumerate(
                re.finditer(r'class="model-row[^"]*"[^>]*data-model="([^"]+)"', raw), 1
            ):
                ranks[m.group(1)] = idx
        if ranks:
            with open(RANKS_CACHE, "w", encoding="utf-8") as f:
                json.dump(ranks, f, ensure_ascii=False)
        return ranks
    except Exception:
        if os.path.exists(RANKS_CACHE):
            with open(RANKS_CACHE, "r", encoding="utf-8") as f:
                return json.load(f)
        return {}


def build_adopted_records(
    overview: dict[str, Any], official_ranks: dict[str, int]
) -> dict[str, Any]:
    hidden = set(overview.get("hiddenModelIds", []))
    display = overview.get("displayNames", {})
    effort_display = overview.get("effortDisplayNames", {})
    metrics = overview.get("metrics", {})
    entries = overview.get("snapshot", {}).get("entries", [])

    valid_entries = []
    for e in entries:
        mid = e.get("model_id", "")
        if not mid or mid in hidden:
            continue
        if e.get("product_kind") == "bot":
            continue
        if not e.get("adopted_scoring_release"):
            continue
        if e.get("overall_score") is None:
            continue
        valid_entries.append(e)

    by_model: dict[str, dict[str, Any]] = {}
    for e in valid_entries:
        mid = e["model_id"]
        cid = e["candidate_id"]
        raw_effort = e.get("reasoning_effort", "default")
        eff_label = effort_display.get(mid, {}).get(raw_effort, raw_effort)
        m_ov = metrics.get(cid, {}).get("overall", {})
        cost = m_ov.get("estimated_api_cost_usd")
        elapsed_ms = m_ov.get("elapsed_ms")
        rec = {
            "candidate_id": cid,
            "model_id": mid,
            "display_name": display.get(mid, mid),
            "effort": eff_label,
            "raw_effort": raw_effort,
            "overall": round(float(e["overall_score"]), 1),
            "overall_raw": float(e["overall_score"]),
            "backend": round(float(e.get("backend_score") or 0), 1),
            "knowledge": round(float(e.get("knowledge_score") or 0), 1),
            "frontend": round(float(e.get("frontend_score") or 0), 1),
            "aesthetic": round(float(e.get("aesthetic_score") or 0), 1),
            "maintainability": round(float(e.get("maintainability_score") or 0), 1),
            "cost_usd": float(cost) if isinstance(cost, (int, float)) else None,
            "elapsed_min": float(elapsed_ms) / 60000.0
            if isinstance(elapsed_ms, (int, float))
            else None,
        }
        for axis in (
            "backend",
            "knowledge",
            "frontend",
            "aesthetic",
            "maintainability",
        ):
            if e.get(axis + "_score") is None:
                rec[axis] = None
        bucket = by_model.setdefault(
            mid,
            {
                "model_id": mid,
                "canon": canon_id(mid),
                "display_name": display.get(mid, mid),
                "official_rank": official_ranks.get(mid),
                "best": None,
                "efforts": [],
            },
        )
        bucket["efforts"].append(rec)

    for bucket in by_model.values():
        bucket["efforts"].sort(key=lambda x: x["overall_raw"], reverse=True)
        bucket["best"] = bucket["efforts"][0]

    ordered = sorted(
        by_model.values(),
        key=lambda b: (
            b["official_rank"] if b["official_rank"] is not None else 9999,
            -b["best"]["overall_raw"],
        ),
    )
    for i, b in enumerate(ordered, 1):
        if b["official_rank"] is None:
            b["official_rank"] = i

    qs = overview.get("qualityScores", {})
    return {
        "published_at": overview.get("snapshot", {}).get("published_at"),
        "batch_id": overview.get("snapshot", {}).get("batch_id"),
        "policy_id": qs.get("policy_id"),
        "weights": qs.get("weights"),
        "models": ordered,
        "by_canon": {b["canon"]: b for b in ordered},
    }


def cmd_top(args: argparse.Namespace) -> None:
    if args.offline:
        from recommend import cached

        overview, source = cached(OVERVIEW_CACHE, args.ttl)
        ranks = {}
    else:
        overview, source = load_overview(args.ttl, args.refresh)
        ranks = load_official_ranks(args.ttl, args.refresh)
    data = build_adopted_records(overview, ranks)
    models = data["models"][: args.limit]

    if args.format == "json":
        print(
            json.dumps(
                {
                    "source": source,
                    **{k: v for k, v in data.items() if k != "by_canon"},
                    "models": models,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    print(
        f"# ModelDial 编程能力五轴榜（来源: {source} | 快照: {data['published_at']}）"
    )
    print(f"权重: {data['weights']} | 策略: `{data['policy_id']}`\n")
    print(
        "| 排名 | 模型 | 最佳档位 | 综合 | 后端(30%) | 知识(25%) | 前端(15%) | 审美(15%) | 维护(15%) | 耗时 | 参考费用 |"
    )
    print(
        "| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"
    )
    for m in models:
        b = m["best"]
        cost_s = f"${b['cost_usd']:.2f}" if b["cost_usd"] is not None else "-"
        time_s = f"{b['elapsed_min']:.1f}m" if b["elapsed_min"] is not None else "-"
        print(
            f"| #{m['official_rank']:02d} | {m['display_name']} (`{m['model_id']}`) | `{b['effort']}` | "
            f"**{b['overall']:.1f}** | {b['backend']:.1f} | {b['knowledge']:.1f} | {b['frontend']:.1f} | "
            f"{b['aesthetic']:.1f} | {b['maintainability']:.1f} | {time_s} | {cost_s} |"
        )


if __name__ == "__main__":
    from recommend import main

    main("modeldial")
