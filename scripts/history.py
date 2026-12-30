#!/usr/bin/env python3
"""Opt-in local statistics, grouped by version, role, difficulty and effort."""

import argparse
import hashlib
import json
import sqlite3
from collections import defaultdict
from statistics import mean
from common import config, canon_id
import contracts
from run_state import database, load, SCALE


def influence(n):
    return 0 if n < 5 else 0.10 if n < 20 else 0.25 if n < 50 else 0.40


def collect(db, run):
    state = load(db, run)
    is_v3 = state.get("schema_version") == 3
    count = 0
    for task_id, t in state["tasks"].items():
        attempts = t["attempts"]
        key = hashlib.sha256(json.dumps([run, task_id]).encode()).hexdigest()
        exhausted = (
            t["status"] == "failed"
            and len(attempts) > state["limits"]["max_retries_per_task"]
        )
        if is_v3:
            valid_verified = contracts.is_valid_stored_verification(task_id, t)
            if t["status"] == "stale" or (t["status"] == "verified" and not valid_verified):
                db.execute("DELETE FROM samples WHERE id=?", (key,))
                continue
            if not attempts or any("actual" not in a or "seconds" not in a for a in attempts):
                continue
            if t["model"] == "unknown" or (not valid_verified and not exhausted):
                continue
        else:
            if t["model"] == "unknown" or (t["status"] != "verified" and not exhausted):
                continue
        costs = [a["actual"] for a in attempts]
        sample = dict(
            model=canon_id(t["model"]),
            role=t["role"],
            difficulty=t["difficulty"],
            effort=t["effort"],
            passed=not exhausted,
            first_pass=not exhausted and len(attempts) == 1,
            retries=len(attempts) - 1,
            seconds=sum(a["seconds"] for a in attempts),
            usd=None if None in costs else sum(costs) / SCALE,
        )
        for metric in ("findings", "confirmed", "major"):
            sample[metric] = sum(a.get(metric, 0) for a in attempts)
        count += db.execute(
            "INSERT OR IGNORE INTO samples VALUES (?,?)", (key, json.dumps(sample))
        ).rowcount
    return {"added": count}


def samples(db):
    return [json.loads(r[0]) for r in db.execute("SELECT data FROM samples")]


def report(db):
    groups = defaultdict(list)
    keys = ("model", "role", "difficulty", "effort")
    for item in samples(db):
        groups[tuple(item[k] for k in keys)].append(item)
    result = []
    for key, group in sorted(groups.items()):
        costs = [x["usd"] for x in group if x["usd"] is not None]
        findings = sum(x.get("findings", 0) for x in group)
        confirmed = sum(x.get("confirmed", 0) for x in group)
        result.append(
            dict(
                zip(keys, key),
                samples=len(group),
                weight=influence(len(group)),
                pass_rate=mean(x["passed"] for x in group),
                first_pass_rate=mean(x["first_pass"] for x in group),
                avg_retries=mean(x["retries"] for x in group),
                avg_seconds=mean(x["seconds"] for x in group),
                avg_known_usd=mean(costs) if costs else None,
                known_charges=len(costs),
                findings=findings,
                confirmed=confirmed,
                confirmation_rate=confirmed / findings if findings else None,
                confirmed_major=sum(x.get("major", 0) for x in group),
            )
        )
    return result


def personalize(rows, role, difficulty):
    with database() as db:
        lookup = {
            (s["model"], s["effort"]): s
            for s in report(db)
            if s["role"] == role and s["difficulty"] == difficulty and s["weight"]
        }
    for row in rows:
        stats = lookup.get((canon_id(row["model"]), row["effort"] or "default"))
        if stats:
            weight = stats["weight"]
            local = 70 * stats["pass_rate"] + 30 * stats["first_pass_rate"]
            row["history"] = dict(
                samples=stats["samples"],
                weight=weight,
                local_score=local,
                base_score=row["score"],
            )
            row["score"] = round((1 - weight) * row["score"] + weight * local, 3)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("command", choices=["collect", "report", "export", "reset"])
    p.add_argument("run", nargs="?")
    p.add_argument("--config")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--apply", action="store_true")
    a = p.parse_args()
    try:
        with database() as db:
            if a.command == "collect":
                if not config(a.config)["history"]["enabled"]:
                    raise ValueError("History is disabled")
                result = collect(db, a.run)
            elif a.command == "report":
                result = report(db)
            elif a.command == "export":
                result = samples(db)
            else:
                result = dict(
                    count=db.execute("SELECT COUNT(*) FROM samples").fetchone()[0],
                    dry_run=not a.apply,
                )
                if a.apply:
                    db.execute("DELETE FROM samples")
        print(json.dumps(result, indent=2))
    except (ValueError, sqlite3.Error, TypeError, KeyError, OSError) as exc:
        p.error(str(exc))
