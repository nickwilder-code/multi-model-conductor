#!/usr/bin/env python3
"""Public arena scores. match uses the unified routing engine."""

from __future__ import annotations
from common import canon_id
import argparse
import concurrent.futures
import json
import os
import re
import time
import urllib.parse
import urllib.request
from typing import Any

HF_FILTER_URL = "https://datasets-server.huggingface.co/filter"
DATASET_ID = "lmarena-ai/leaderboard-dataset"
CACHE_DIR = os.path.expanduser("~/.cache/multi-model-conductor")
ARENA_CACHE = os.path.join(CACHE_DIR, "arena_leaderboard.json")
DEFAULT_TTL = 21600  # 6 hours

BOARDS: dict[str, tuple[str, str, str]] = {
    "coding": ("text", "coding", "Coding（通用编程）"),
    "webdev": ("webdev", "overall", "WebDev（前端/界面开发）"),
    "hard_prompts": ("text", "hard_prompts", "Hard Prompts（复杂推理/架构）"),
    "overall": ("text", "overall", "Text Overall（综合理解）"),
    "agent": ("agent", "overall", "Agent（多步工程实战）"),
}

EFFORT_PAREN_RE = re.compile(
    r"\s*\((max|xhigh|high|medium|low|minimal|none|default|thinking|no[- ]thinking)\)\s*$",
    re.IGNORECASE,
)


def split_arena_model_effort(model_name: str) -> tuple[str, str, str]:
    """Split 'GPT-6.3 Astra (Max)' -> (base_name, canon_base, effort_lower)."""
    s = model_name.strip()
    m = EFFORT_PAREN_RE.search(s)
    if m:
        effort = m.group(1).lower().replace(" ", "-")
        base = s[: m.start()].strip()
    else:
        effort = "default"
        base = s
    return base, canon_id(base), effort


def fetch_board(
    board_key: str, limit: int = 100, timeout: int = 20
) -> list[dict[str, Any]]:
    cfg, cat, _ = BOARDS[board_key]
    params = urllib.parse.urlencode(
        {
            "dataset": DATASET_ID,
            "config": cfg,
            "split": "latest",
            "where": f"\"category\"='{cat}'",
            "offset": 0,
            "length": limit,
        }
    )
    url = f"{HF_FILTER_URL}?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "multi-model-conductor/1.0 (+https://arena.ai/leaderboard)"
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return [r["row"] for r in data.get("rows", [])]


def load_arena_snapshot(
    ttl: int = DEFAULT_TTL, refresh: bool = False
) -> tuple[dict[str, Any], str]:
    os.makedirs(CACHE_DIR, exist_ok=True)
    now = time.time()
    if not refresh and os.path.exists(ARENA_CACHE):
        age = now - os.path.getmtime(ARENA_CACHE)
        if age <= ttl:
            with open(ARENA_CACHE, "r", encoding="utf-8") as f:
                return json.load(f), f"cache ({int(age)}s old)"
    try:
        boards_data: dict[str, list[dict[str, Any]]] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(BOARDS)) as ex:
            futs = {ex.submit(fetch_board, k, 100): k for k in BOARDS}
            for fut in concurrent.futures.as_completed(futs):
                k = futs[fut]
                boards_data[k] = fut.result()
        pub_dates = [
            rows[0].get("leaderboard_publish_date")
            for rows in boards_data.values()
            if rows and rows[0].get("leaderboard_publish_date")
        ]
        snapshot = {
            "published_at": max(pub_dates) if pub_dates else None,
            "dataset": DATASET_ID,
            "boards": boards_data,
        }
        with open(ARENA_CACHE, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False)
        return snapshot, "live"
    except Exception as exc:
        if os.path.exists(ARENA_CACHE):
            with open(ARENA_CACHE, "r", encoding="utf-8") as f:
                return json.load(f), f"stale-cache (fetch failed: {exc})"
        raise RuntimeError(
            f"Failed to fetch Arena AI leaderboard dataset and no cache available: {exc}"
        )


def _board_value(board_key: str, row: dict[str, Any]) -> float | None:
    if board_key == "agent":
        v = row.get("score")
        return float(v) if isinstance(v, (int, float)) else None
    v = row.get("rating")
    return float(v) if isinstance(v, (int, float)) else None


def build_arena_index(snapshot: dict[str, Any]) -> dict[str, Any]:
    boards = snapshot.get("boards", {})
    ranges: dict[str, tuple[float, float]] = {}
    for bk, rows in boards.items():
        vals = [_board_value(bk, r) for r in rows]
        vals_f = [v for v in vals if v is not None]
        if vals_f:
            ranges[bk] = (min(vals_f), max(vals_f))
        else:
            ranges[bk] = (0.0, 1.0)

    def norm(bk: str, val: float | None) -> float | None:
        if val is None:
            return None
        lo, hi = ranges[bk]
        if hi <= lo:
            return 80.0
        # Map top-100 range into 35..100 so top-100 Arena models stay distinguishable yet realistic.
        return round(35.0 + 65.0 * (val - lo) / (hi - lo), 1)

    by_canon: dict[str, dict[str, Any]] = {}
    for bk, rows in boards.items():
        for row in rows:
            mname = str(row.get("model_name") or "").strip()
            if not mname:
                continue
            val = _board_value(bk, row)
            if val is None:
                continue
            base_name, c, eff = split_arena_model_effort(mname)
            bucket = by_canon.setdefault(
                c,
                {
                    "canon": c,
                    "display_name": base_name,
                    "organization": row.get("organization"),
                    "efforts": {},
                },
            )
            eff_entry = bucket["efforts"].setdefault(
                eff,
                {
                    "effort": eff,
                    "raw_name": mname,
                    "boards": {},
                    "cost_usd": None,
                },
            )
            rank_val = (
                int(round(float(row["rank"]))) if row.get("rank") is not None else None
            )
            eff_entry["boards"][bk] = {
                "raw": round(val, 4 if bk == "agent" else 1),
                "norm": norm(bk, val),
                "rank": rank_val,
            }
            if bk == "agent" and isinstance(row.get("cost_per_task_p50"), (int, float)):
                eff_entry["cost_usd"] = float(row["cost_per_task_p50"])

    for bucket in by_canon.values():
        eff_list = []
        for eff_entry in bucket["efforts"].values():
            b = eff_entry["boards"]

            def bnorm(bk: str) -> float | None:
                if bk in b and b[bk].get("norm") is not None:
                    return b[bk]["norm"]
                return None

            c_n = bnorm("coding")
            w_n = bnorm("webdev")
            h_n = bnorm("hard_prompts")
            o_n = bnorm("overall")
            a_n = bnorm("agent")

            def wavg(pairs: list[tuple[float | None, float]]) -> float:
                num = sum(v * w for v, w in pairs if v is not None)
                den = sum(w for v, w in pairs if v is not None)
                return round(num / den, 1) if den > 0 else 0.0

            backend = wavg([(c_n, 0.60), (a_n, 0.40), (h_n, 0.15)])
            knowledge = wavg([(h_n, 0.60), (o_n, 0.40), (c_n, 0.15)])
            frontend = wavg([(w_n, 0.85), (c_n, 0.15)])
            aesthetic = frontend
            maintainability = wavg([(c_n, 0.50), (h_n, 0.30), (a_n, 0.20)])
            overall_syn = wavg(
                [(c_n, 0.30), (w_n, 0.25), (h_n, 0.20), (o_n, 0.10), (a_n, 0.15)]
            )

            eff_list.append(
                {
                    "effort": eff_entry["effort"],
                    "raw_name": eff_entry["raw_name"],
                    "boards": b,
                    "cost_usd": eff_entry["cost_usd"],
                    "overall": overall_syn,
                    "agent": a_n,
                    "backend": backend,
                    "knowledge": knowledge,
                    "frontend": frontend,
                    "aesthetic": aesthetic,
                    "maintainability": maintainability,
                }
            )
        eff_list.sort(key=lambda x: (x["overall"], x["backend"]), reverse=True)
        bucket["efforts_list"] = eff_list
        bucket["best"] = eff_list[0]

    return {
        "published_at": snapshot.get("published_at"),
        "dataset": snapshot.get("dataset"),
        "ranges": ranges,
        "by_canon": by_canon,
    }


def cmd_top(args: argparse.Namespace) -> None:
    if args.offline:
        from recommend import cached

        snap, source = cached(ARENA_CACHE, args.ttl)
    else:
        snap, source = load_arena_snapshot(args.ttl, args.refresh)
    rows = snap.get("boards", {}).get(args.board, [])[: args.limit]
    if args.format == "json":
        print(
            json.dumps(
                {
                    "source": source,
                    "published_at": snap.get("published_at"),
                    "board": args.board,
                    "rows": rows,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    _, _, label = BOARDS[args.board]
    print(
        f"# Arena AI 榜单 — {label}（来源: {source} | 发布日期: {snap.get('published_at')}）\n"
    )
    if args.board == "agent":
        print("| 排名 | 模型 | 机构 | Agent Score | 中位任务费用 (p50) | 会话数 |")
        print("| :---: | :--- | :--- | :---: | :---: | :---: |")
        for r in rows:
            cost_s = (
                f"${r['cost_per_task_p50']:.2f}"
                if isinstance(r.get("cost_per_task_p50"), (int, float))
                else "-"
            )
            sess = (
                int(r["session_count"])
                if isinstance(r.get("session_count"), (int, float))
                else "-"
            )
            print(
                f"| #{int(r['rank']):02d} | {r['model_name']} | {r.get('organization', '-')} | **{r['score']:.4f}** | {cost_s} | {sess} |"
            )
    else:
        print("| 排名 | 模型 | 机构 | Arena Elo | 95% CI | 投票数 |")
        print("| :---: | :--- | :--- | :---: | :---: | :---: |")
        for r in rows:
            ci = (
                f"[{r['rating_lower']:.0f}, {r['rating_upper']:.0f}]"
                if r.get("rating_lower") and r.get("rating_upper")
                else "-"
            )
            votes = (
                int(r["vote_count"])
                if isinstance(r.get("vote_count"), (int, float))
                else "-"
            )
            print(
                f"| #{int(round(r['rank'])):02d} | {r['model_name']} | {r.get('organization', '-')} | **{r['rating']:.1f}** | {ci} | {votes} |"
            )


if __name__ == "__main__":
    from recommend import main

    main("arena")
