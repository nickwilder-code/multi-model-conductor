#!/usr/bin/env python3
"""Jev (TypeSafe System One) 快速裁决助手，供 multi-model-conductor 调用。

子命令（均从 stdin 或 --state 读取内容，输出单行 JSON；失败时 ok=false，调用方应降级）：
  route   --candidates '<json list: [{"id":"codex","model":"gpt-5.4","desc":"..."}]>'  选最匹配模型
  triage  判断子模型提问能否由主 Agent 依据已有上下文直接回答 (noul)
  gate    判断 diff/产出是否符合任务契约 (noul)
  score   --levels "低,中,高" --question "..."  对状态按有序等级评分

密钥：环境变量 TYPESAFE_API_KEY，或 ~/.config/jev/env 中的 TYPESAFE_API_KEY=...
"""

from common import config
import argparse
import json
import os
import sys
import urllib.request
import urllib.error

URL = "https://api.typesafe.ai/v1/systemone"
MODEL = os.environ.get("JEV_MODEL", "jev-latest")


def load_key():
    k = os.environ.get("TYPESAFE_API_KEY")
    if k:
        return k
    p = os.path.expanduser("~/.config/jev/env")
    if os.path.exists(p):
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line.startswith("TYPESAFE_API_KEY="):
                return line.split("=", 1)[1].strip().strip("\"'")
    return None


def call(state, questions, timeout=20, *, enabled=False):
    if enabled is not True:
        return {"ok": False, "error": "external decision API disabled"}
    key = load_key()
    if not key:
        return {"ok": False, "error": "missing TYPESAFE_API_KEY"}
    body = json.dumps({"model": MODEL, "state": state, "questions": questions}).encode()
    req = urllib.request.Request(
        URL,
        body,
        {"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return {"ok": True, **json.load(r)}
    except urllib.error.HTTPError as e:
        return {"ok": False, "error": f"http {e.code}"}
    except Exception as e:
        return {"ok": False, "error": type(e).__name__}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["route", "triage", "gate", "score"])
    ap.add_argument("--state", help="待评估内容；缺省读 stdin")
    ap.add_argument("--candidates", help="route: 候选 JSON 列表")
    ap.add_argument("--question", help="score/gate/triage 自定义问题")
    ap.add_argument("--levels", help="score: 逗号分隔等级(低->高)")
    ap.add_argument("--min-confidence", type=float, default=0.6)
    ap.add_argument("--config")
    a = ap.parse_args()
    enabled = config(a.config)["privacy"]["allow_external_decision_api"]
    if not enabled:
        print(
            json.dumps(
                {
                    "ok": False,
                    "fallback": True,
                    "error": "external decision API disabled",
                }
            )
        )
        return
    from functools import partial

    send = partial(call, enabled=True)
    state = a.state if a.state is not None else sys.stdin.read()

    if a.cmd == "route":
        cands = json.loads(a.candidates or "[]")
        if not cands:
            sys.exit(print(json.dumps({"ok": False, "error": "no candidates"})) or 1)
        crit = {f"{c['id']}|{c.get('model', '')}": c.get("desc", "") for c in cands}
        res = send(
            state,
            {
                "route": {
                    "type": "choice",
                    "criteria": crit,
                    "instructions": "Pick the model best suited to execute this sub-task. Each option describes when it applies.",
                }
            },
        )
        key = "route"
    elif a.cmd == "triage":
        res = send(
            state,
            {
                "answerable": {
                    "type": "noul",
                    "instructions": a.question
                    or "The state contains a sub-agent's question plus known project context. Is the question fully answerable from the given context without new business decisions?",
                }
            },
        )
        key = "answerable"
    elif a.cmd == "gate":
        res = send(
            state,
            {
                "conforms": {
                    "type": "noul",
                    "instructions": a.question
                    or "The state contains a task contract and the resulting diff/summary. Does the result fully satisfy the contract without out-of-scope changes?",
                }
            },
        )
        key = "conforms"
    else:
        res = send(
            state,
            {
                "s": {
                    "type": "score",
                    "instructions": a.question or "Rate this.",
                    "criteria": [
                        x.strip() for x in (a.levels or "low,medium,high").split(",")
                    ],
                }
            },
        )
        key = "s"

    if (
        res.get("ok")
        and isinstance(res.get("answers"), dict)
        and isinstance(res["answers"].get(key), dict)
        and "type" in res["answers"][key]
    ):
        ans = res["answers"][key]
        out = {
            "ok": True,
            "type": ans["type"],
            **{k: v for k, v in ans.items() if k != "type"},
        }
        conf = ans.get("confidence")
        out["fallback"] = not (
            isinstance(conf, (int, float)) and a.min_confidence <= conf <= 1
        ) or (a.cmd == "route" and ans.get("choice") not in crit)
    else:
        out = {
            "ok": False,
            "fallback": True,
            "error": res.get("error", "invalid response"),
        }
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
