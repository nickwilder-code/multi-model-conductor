"""Shared capability and local policy handling."""

from __future__ import annotations
import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def config(path=None):
    cfg = json.loads((ROOT / "config/default.json").read_text())
    if path:
        extra = json.loads(Path(path).expanduser().read_text())
        for key, value in extra.items():
            if key not in cfg:
                raise ValueError("Unknown config key: " + key)
            if isinstance(cfg[key], dict):
                if not isinstance(value, dict) or value.keys() - cfg[key].keys():
                    raise ValueError("Invalid section: " + key)
                cfg[key].update(value)
            else:
                cfg[key] = value
    if not all(type(v) is bool for v in cfg["privacy"].values()):
        raise ValueError("Privacy flags must be boolean")
    if not all(
        isinstance(v, (int, float)) and 0 < v < 1 for v in cfg["arena_share"].values()
    ):
        raise ValueError("Invalid board shares")
    b = cfg["budget"]
    for key in (
        "max_parallel_agents",
        "max_total_tasks",
        "max_retries_per_task",
        "max_review_rounds",
    ):
        if type(b[key]) is not int or b[key] < (
            0 if key == "max_retries_per_task" else 1
        ):
            raise ValueError("Invalid limit: " + key)
    cap = b["max_cost_usd"]
    if cap is not None and (
        type(cap) not in (int, float) or not 0 <= cap < float("inf")
    ):
        raise ValueError("Invalid USD budget")
    r = cfg["review"]
    if (
        r["strategy"] not in ("adaptive", "single", "dual")
        or any(type(r[k]) is not int for k in ("min_reviewers", "max_reviewers"))
        or not 0 <= r["min_reviewers"] <= r["max_reviewers"] <= 2
    ):
        raise ValueError("Invalid review policy")
    sd = cfg["subdelegation"]
    if (
        type(sd["enabled"]) is not bool
        or type(sd["max_depth"]) is not int
        or not 0 <= sd["max_depth"] <= 3
        or type(sd["max_subagents_per_task"]) is not int
        or not 1 <= sd["max_subagents_per_task"] <= 10
    ):
        raise ValueError("Invalid subdelegation policy")
    if any(
        type(v) is not bool
        for v in (
            cfg["history"]["enabled"],
            r["avoid_author_model"],
            r["prefer_cross_family"],
        )
    ) or cfg["output"] not in ("compact", "normal", "verbose"):
        raise ValueError("Invalid history, review or output settings")
    return cfg


MODEL_ALIASES = {
    "claudehaiku55": "haiku55",
    "haiku55": "haiku55",
    "claudesonnet55": "claudesonnet55",
    "claudeopus55": "claudeopus55",
    "gemini38flash": "gemini38flashhigh",
    "gemini38flashhigh": "gemini38flashhigh",
    "gemini4neon": "gemini4neon",
    "gemini4hydrogen": "gemini4hydrogen",
    "gemini4argon": "gemini4argon",
    "gemini4carbon": "gemini4carbon",
    "grok47": "grok47",
    "glm53": "glm53",
    "glm53flash": "glm53flash",
    "deepseekflash": "deepseekflash",
    "gpt63astra": "gpt63astra",
}


def canon_id(raw_id: str) -> str:
    s = raw_id.strip()
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list) and arr:
                s = str(arr[-1])
        except Exception:
            pass
    if "/" in s:
        s = s.split("/")[-1]
    if s.startswith("cd-"):
        s = s[3:]
    alnum = re.sub(r"[^a-z0-9]", "", s.lower())
    return MODEL_ALIASES.get(alnum, alnum)


def _parse_model_spec(spec: str) -> tuple[str, str, str]:
    """Parse 'provider:model', 'provider/model', or 'model' into (provider_id, model_id, label)."""
    s = spec.strip()
    if ":" in s:
        prov, mid = s.split(":", 1)
        prov, mid = prov.strip() or "default", mid.strip()
        label = mid.split("/")[-1] if "/" in mid else mid
        return prov, mid, label
    if "/" in s:
        prov, tail = s.split("/", 1)
        return prov.strip() or "default", s, tail.strip() or s
    return "default", s, s


def normalize_capabilities(raw: Any) -> dict[str, Any]:
    """Normalize T3 Code orchestrator_capabilities or generic host model lists into a unified schema."""
    if isinstance(raw, dict) and isinstance(raw.get("providers"), list):
        return raw

    items: list[Any]
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict) and isinstance(raw.get("models"), list):
        items = raw["models"]
    else:
        raise SystemExit(
            "无法识别的能力输入格式：请提供 T3 Code orchestrator_capabilities JSON、"
            '{"models": [...]}、模型数组，或直接使用 --models "model1,model2"'
        )

    buckets: dict[str, dict[str, Any]] = {}
    for entry in items:
        if isinstance(entry, str):
            if not entry.strip():
                continue
            pid, mid, mlabel = _parse_model_spec(entry)
            pname = pid
            dk = ""
            options: list[dict[str, Any]] = []
            fav = False
        elif isinstance(entry, dict):
            mid = str(entry.get("model") or entry.get("id") or "").strip()
            if not mid:
                continue
            default_pid, _, default_label = _parse_model_spec(mid)
            pid = (
                str(
                    entry.get("providerInstanceId")
                    or entry.get("provider")
                    or default_pid
                ).strip()
                or "default"
            )
            pname = str(entry.get("providerName") or entry.get("displayName") or pid)
            mlabel = str(entry.get("label") or entry.get("name") or default_label)
            dk = str(entry.get("driverKind") or "")
            fav = bool(entry.get("favorite", False))
            options = list(entry.get("options") or [])
            efforts = entry.get("efforts") or entry.get("availableEfforts")
            if not options and isinstance(efforts, list) and efforts:
                opt_key = str(entry.get("optionKey") or "effort")
                options = [{"id": opt_key, "values": [str(v) for v in efforts]}]
        else:
            continue

        prov = buckets.setdefault(
            pid,
            {
                "providerInstanceId": pid,
                "displayName": pname,
                "driverKind": dk,
                "canRunChildTask": True,
                "models": [],
            },
        )
        prov["models"].append(
            {
                "id": mid,
                "label": mlabel,
                "options": options,
                "favorite": fav,
                "canRunChildTask": entry.get("canRunChildTask", True)
                if isinstance(entry, dict)
                else True,
            }
        )

    return {"providers": list(buckets.values())}


def load_capabilities(args: argparse.Namespace) -> dict[str, Any]:
    if getattr(args, "models", None):
        raw_list = [x.strip() for x in args.models.split(",") if x.strip()]
        return normalize_capabilities(raw_list)
    if args.caps_file:
        with open(args.caps_file, "r", encoding="utf-8") as f:
            return normalize_capabilities(json.load(f))
    if args.caps_json:
        return normalize_capabilities(json.loads(args.caps_json))
    return normalize_capabilities(json.load(sys.stdin))


def extract_effort_options(model_obj: dict[str, Any]) -> tuple[str | None, list[str]]:
    for opt in model_obj.get("options") or []:
        oid = opt.get("id", "")
        if oid in (
            "reasoningEffort",
            "effort",
            "thinking_level",
            "thought_level",
            "reasoning_effort",
        ):
            values = opt.get("values", [])
            if not isinstance(values, list):
                raise ValueError("Expected array of effort values")
            vals = [v for v in values if isinstance(v, str) and v and v != "_t3/empty"]
            return oid, vals
    return None, []


def reviewer_count(policy, risk):
    count = {
        "single": 1,
        "dual": 2,
        "adaptive": {"low": 0, "medium": 1, "high": 2, "critical": 2}[risk],
    }[policy["strategy"]]
    count = max(policy["min_reviewers"], min(policy["max_reviewers"], count))
    if risk == "critical":
        count = 2
    return count
