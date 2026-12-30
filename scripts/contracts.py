#!/usr/bin/env python3
"""Runtime V3 pure protocol contracts: order validation, write conflicts,
artifact/report digests, verification evidence, and invalidation scope.

Every exported function is pure (no DB, network, subprocess, or model launch)
and raises ``ValueError`` on invalid input.  See ``references/runtime-v3.md``.
"""

import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path, PureWindowsPath

OPAQUE_ID_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")

REQUIRED_ORDER_KEYS = frozenset({"id", "role", "depends_on", "writes", "checks"})
OPTIONAL_ORDER_KEYS = frozenset({"difficulty", "round", "model", "effort"})
EVIDENCE_KEYS = frozenset({"task", "attempt", "artifact", "checks", "verifier"})
CHECK_KEYS = frozenset({"id", "result", "ref"})

DEFAULT_DIFFICULTY = 3
DEFAULT_ROUND = 1
DEFAULT_MODEL = "unknown"
DEFAULT_EFFORT = "default"
MAX_REF_LENGTH = 256
_READ_CHUNK = 1 << 20


# ---------------------------------------------------------------------------
# Primitive validators
# ---------------------------------------------------------------------------


def _require_identifier(value, label):
    if not isinstance(value, str) or OPAQUE_ID_RE.fullmatch(value) is None:
        raise ValueError("Invalid opaque ID: " + label)
    return value


def _require_sha256(value, label):
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        raise ValueError(label + " must be a 64-character lowercase hex SHA-256")
    return value


def _canonical_json_bytes(obj):
    text = json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    return text.encode("utf-8")


def _validate_write_path(path):
    """Validate one repo-relative POSIX write declaration and return it."""
    if not isinstance(path, str):
        raise ValueError("Write path must be a string")
    if not path:
        raise ValueError("Write path must not be empty")
    if path.strip() != path:
        raise ValueError("Write path must not have leading/trailing whitespace")
    if any(unicodedata.category(ch) == "Cc" for ch in path):
        raise ValueError("Write path must not contain control characters")
    if path.startswith("/"):
        raise ValueError("Write path must be repository-relative")
    if "\\" in path:
        raise ValueError("Write path must not contain backslashes")
    if PureWindowsPath(path).drive != "":
        raise ValueError("Write path must not contain a drive letter")
    is_dir = path.endswith("/")
    core = path[:-1] if is_dir else path
    if not core:
        raise ValueError("Write path must not be empty")
    for segment in core.split("/"):
        if segment == "":
            raise ValueError("Write path must not contain empty segments")
        if segment in (".", ".."):
            raise ValueError("Write path must not contain '.' or '..' segments")
        if segment.casefold() == ".git":
            raise ValueError("Write path must not target .git")
    return path


def _normalize_writes(writes, *, label="writes", allow_empty=True):
    if not isinstance(writes, list):
        raise ValueError(label + " must be a list")
    if not allow_empty and not writes:
        raise ValueError(label + " must be a non-empty list")
    result = []
    seen = set()
    for item in writes:
        path = _validate_write_path(item)
        if path in seen:
            raise ValueError("Duplicate write path: " + path)
        seen.add(path)
        result.append(path)
    return result


def _conflict_keys(writes):
    """Normalized comparison keys: strip one trailing '/', casefold."""
    return [p[:-1].casefold() if p.endswith("/") else p.casefold() for p in writes]


def _keys_conflict(keys_a, keys_b):
    for pa in keys_a:
        for pb in keys_b:
            if pa == pb or pb.startswith(pa + "/") or pa.startswith(pb + "/"):
                return True
    return False


def _is_covered_by_writes(deleted_path, normalized_writes):
    """Directional scope check: a file spec covers only itself; a directory spec
    (ending with '/') covers strictly nested paths beneath that directory."""
    target = deleted_path.casefold()
    for spec in normalized_writes:
        if spec.endswith("/"):
            if target.startswith(spec.casefold()):
                return True
        else:
            if target == spec.casefold():
                return True
    return False


# ---------------------------------------------------------------------------
# Task order schema
# ---------------------------------------------------------------------------


def validate_order(order):
    """Validate a single V3 task order dict and return its normalized form."""
    if not isinstance(order, dict):
        raise ValueError("Task order must be an object")
    if any(not isinstance(k, str) for k in order):
        raise ValueError("Task order keys must be strings")
    keys = set(order.keys())
    missing = REQUIRED_ORDER_KEYS - keys
    if missing:
        raise ValueError("Missing task order field(s): " + ", ".join(sorted(missing)))
    unknown = keys - REQUIRED_ORDER_KEYS - OPTIONAL_ORDER_KEYS
    if unknown:
        raise ValueError("Unknown task order field(s): " + ", ".join(sorted(unknown)))

    task_id = _require_identifier(order["id"], "id")
    role = _require_identifier(order["role"], "role")

    raw_deps = order["depends_on"]
    if not isinstance(raw_deps, list):
        raise ValueError("depends_on must be a list")
    depends_on = []
    seen_deps = set()
    for dep in raw_deps:
        dep_id = _require_identifier(dep, "depends_on")
        if dep_id in seen_deps:
            raise ValueError("Duplicate depends_on entry: " + dep_id)
        seen_deps.add(dep_id)
        depends_on.append(dep_id)

    writes = _normalize_writes(order["writes"], label="writes", allow_empty=True)

    raw_checks = order["checks"]
    if not isinstance(raw_checks, list) or not raw_checks:
        raise ValueError("checks must be a non-empty list")
    checks = []
    seen_checks = set()
    for check in raw_checks:
        check_id = _require_identifier(check, "checks")
        if check_id in seen_checks:
            raise ValueError("Duplicate check id: " + check_id)
        seen_checks.add(check_id)
        checks.append(check_id)

    difficulty = order.get("difficulty", DEFAULT_DIFFICULTY)
    if type(difficulty) not in (int, float):
        raise ValueError("Invalid difficulty")
    if isinstance(difficulty, float) and (
        difficulty != difficulty or difficulty in (float("inf"), float("-inf"))
    ):
        raise ValueError("Invalid difficulty")
    if not 1 <= difficulty <= 5:
        raise ValueError("Invalid difficulty")

    round_no = order.get("round", DEFAULT_ROUND)
    if type(round_no) is not int or round_no < 1:
        raise ValueError("Invalid round")

    model = _require_identifier(order.get("model", DEFAULT_MODEL), "model")
    effort = _require_identifier(order.get("effort", DEFAULT_EFFORT), "effort")

    return {
        "id": task_id,
        "role": role,
        "depends_on": depends_on,
        "writes": writes,
        "checks": checks,
        "difficulty": difficulty,
        "round": round_no,
        "model": model,
        "effort": effort,
    }


# ---------------------------------------------------------------------------
# Write conflict detection
# ---------------------------------------------------------------------------


def writes_conflict(writes_a, writes_b):
    """Return True iff two validated write declarations overlap."""
    keys_a = _conflict_keys(_normalize_writes(writes_a, label="writes_a"))
    keys_b = _conflict_keys(_normalize_writes(writes_b, label="writes_b"))
    return _keys_conflict(keys_a, keys_b)


def find_write_conflicts(task_writes):
    """Return sorted pairwise conflicting (task_a, task_b) pairs, task_a < task_b."""
    if not isinstance(task_writes, dict):
        raise ValueError("task_writes must be a mapping")
    normalized = {}
    for task_id, writes in task_writes.items():
        if not isinstance(task_id, str):
            raise ValueError("Task IDs must be strings")
        normalized[task_id] = _conflict_keys(
            _normalize_writes(writes, label="writes")
        )
    ids = sorted(normalized)
    conflicts = []
    for i, tid_a in enumerate(ids):
        for tid_b in ids[i + 1 :]:
            if _keys_conflict(normalized[tid_a], normalized[tid_b]):
                conflicts.append((tid_a, tid_b))
    return conflicts


# ---------------------------------------------------------------------------
# Artifact digests
# ---------------------------------------------------------------------------


def _is_within(root, target):
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _resolve_inside(root, path):
    """Resolve symlinks for *path*; raise if the result escapes *root*."""
    try:
        real = Path(os.path.realpath(os.fspath(path)))
    except (OSError, ValueError) as exc:
        raise ValueError("Symlink escapes repository") from exc
    if not _is_within(root, real):
        raise ValueError("Symlink escapes repository")
    return real


def _locate(root, parts):
    """Walk *parts* under *root*, validating every symlink.

    Returns ``(kind, physical_path)`` where kind is one of ``"missing"``,
    ``"symlink"`` (final component only), ``"dir"``, ``"file"``, ``"other"``.
    """
    current = root
    last = len(parts) - 1
    for index, segment in enumerate(parts):
        candidate = current / segment
        try:
            is_link = candidate.is_symlink()
        except OSError as exc:
            raise ValueError(str(exc)) from exc
        if is_link:
            real = _resolve_inside(root, candidate)
            if index == last:
                return "symlink", candidate
            try:
                traversable = real.exists() and real.is_dir()
            except OSError as exc:
                raise ValueError(str(exc)) from exc
            if not traversable:
                return "missing", None
            current = real
            continue
        try:
            exists = candidate.exists()
        except OSError:
            exists = False
        if index == last:
            if candidate.is_dir():
                return "dir", candidate
            if candidate.is_file():
                return "file", candidate
            if exists:
                return "other", candidate
            return "missing", None
        if not exists or not candidate.is_dir():
            return "missing", None
        current = candidate
    return "missing", None


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(_READ_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _symlink_entry(root, path, logical):
    _resolve_inside(root, path)
    try:
        target = os.readlink(os.fspath(path))
        encoded = target.encode("utf-8")
    except (OSError, UnicodeEncodeError) as exc:
        raise ValueError(str(exc)) from exc
    return {
        "path": logical,
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "type": "symlink",
    }


def _walk_directory(root, physical_dir, logical_prefix, entries):
    try:
        with os.scandir(physical_dir) as iterator:
            children = list(iterator)
    except OSError as exc:
        raise ValueError(str(exc)) from exc
    for child in children:
        name = child.name
        if name.casefold() == ".git":
            continue
        child_path = physical_dir / name
        logical = logical_prefix + name
        try:
            if child.is_symlink():
                entries[logical] = _symlink_entry(root, child_path, logical)
            elif child.is_dir(follow_symlinks=False):
                _walk_directory(root, child_path, logical + "/", entries)
            elif child.is_file(follow_symlinks=False):
                entries[logical] = {
                    "path": logical,
                    "sha256": _sha256_file(child_path),
                    "type": "file",
                }
            else:
                raise ValueError("Unsupported filesystem entry: " + logical)
        except OSError as exc:
            raise ValueError(str(exc)) from exc


def _collect_directory(root, spec, entries):
    parts = spec[:-1].split("/")
    kind, physical = _locate(root, parts)
    if kind == "missing":
        entries[spec] = {"path": spec, "sha256": None, "type": "deleted"}
    elif kind == "dir":
        _walk_directory(root, physical, spec, entries)
    elif kind == "symlink":
        real = _resolve_inside(root, physical)
        if real.is_dir():
            _walk_directory(root, real, spec, entries)
        else:
            raise ValueError("Directory path must end with '/'")
    else:
        raise ValueError("Directory path must end with '/'")


def _collect_file(root, spec, entries):
    parts = spec.split("/")
    kind, physical = _locate(root, parts)
    if kind == "missing":
        entries[spec] = {"path": spec, "sha256": None, "type": "deleted"}
    elif kind == "dir":
        raise ValueError("Directory path must end with '/'")
    elif kind == "symlink":
        entries[spec] = _symlink_entry(root, physical, spec)
    elif kind == "file":
        try:
            digest = _sha256_file(physical)
        except OSError as exc:
            raise ValueError(str(exc)) from exc
        entries[spec] = {"path": spec, "sha256": digest, "type": "file"}
    else:
        raise ValueError("Unsupported filesystem entry: " + spec)


def compute_artifact_digest(repo_root, writes, *, deleted=None):
    """Compute the canonical file-deliverable artifact digest (Section 3A)."""
    if not isinstance(repo_root, (str, os.PathLike)):
        raise ValueError("repo_root must be a path")
    try:
        root = Path(repo_root).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    if not root.is_dir():
        raise ValueError("Repository root must be a directory")

    normalized_writes = _normalize_writes(writes, label="writes", allow_empty=False)
    if deleted is not None and not isinstance(deleted, list):
        raise ValueError("deleted must be a list")

    entries = {}
    for spec in normalized_writes:
        if spec.endswith("/"):
            _collect_directory(root, spec, entries)
        else:
            _collect_file(root, spec, entries)

    if deleted is not None:
        for item in deleted:
            path = _validate_write_path(item)
            if path.endswith("/"):
                raise ValueError("Deleted paths must not be directories")
            if not _is_covered_by_writes(path, normalized_writes):
                raise ValueError("Deleted path is not covered by writes: " + path)
            kind, _physical = _locate(root, path.split("/"))
            if kind != "missing":
                raise ValueError("Deleted path still exists on disk: " + path)
            entries[path] = {"path": path, "sha256": None, "type": "deleted"}

    manifest = {
        "entries": [entries[path] for path in sorted(entries)],
        "kind": "files",
    }
    return hashlib.sha256(_canonical_json_bytes(manifest)).hexdigest()


def compute_report_digest(content):
    """Compute the read-only report artifact digest over exact report bytes."""
    if not isinstance(content, bytes):
        raise ValueError("Report content must be bytes")
    return hashlib.sha256(content).hexdigest()


# ---------------------------------------------------------------------------
# Verification evidence
# ---------------------------------------------------------------------------


def _validate_ref(value, label):
    if not isinstance(value, str):
        raise ValueError(label + " must be a string")
    if not 1 <= len(value) <= MAX_REF_LENGTH:
        raise ValueError(label + " length out of range")
    if value.strip() == "":
        raise ValueError(label + " must not be blank")
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError(label + " must be a single line")
    if not value.isprintable():
        raise ValueError(label + " must be printable")
    return value


def validate_evidence(task, attempt_no, artifact, evidence, *, task_id=None):
    """Validate verification evidence against a task and its attempt record."""
    if not isinstance(task, dict):
        raise ValueError("task must be an object")

    embedded = None
    if "id" in task:
        embedded = _require_identifier(task["id"], "task id")
    explicit = None
    if task_id is not None:
        explicit = _require_identifier(task_id, "task_id")
    if embedded is None and explicit is None:
        raise ValueError("Task ID is required")
    if embedded is not None and explicit is not None and embedded != explicit:
        raise ValueError("Task ID mismatch")
    expected_task_id = embedded if embedded is not None else explicit

    attempts = task.get("attempts")
    if not isinstance(attempts, list):
        raise ValueError("task attempts must be a list")
    if type(attempt_no) is not int or not 1 <= attempt_no <= len(attempts):
        raise ValueError("Invalid attempt number")
    attempt = attempts[attempt_no - 1]
    if not isinstance(attempt, dict):
        raise ValueError("Invalid attempt record")
    recorded_artifact = _require_sha256(attempt.get("artifact"), "recorded artifact")

    raw_task_checks = task.get("checks")
    if not isinstance(raw_task_checks, list) or not raw_task_checks:
        raise ValueError("task checks must be a non-empty list")
    task_checks = []
    for item in raw_task_checks:
        task_checks.append(_require_identifier(item, "task check id"))
    if len(set(task_checks)) != len(task_checks):
        raise ValueError("task checks must be unique")

    recomputed_artifact = _require_sha256(artifact, "artifact")
    if recomputed_artifact != recorded_artifact:
        raise ValueError("Artifact digest does not match recorded attempt artifact")

    if not isinstance(evidence, dict):
        raise ValueError("evidence must be an object")
    if set(evidence.keys()) != EVIDENCE_KEYS:
        raise ValueError(
            "evidence must have exact keys task, attempt, artifact, checks, verifier"
        )

    ev_task = evidence["task"]
    if not isinstance(ev_task, str) or ev_task != expected_task_id:
        raise ValueError("Evidence task ID does not match")

    ev_attempt = evidence["attempt"]
    if type(ev_attempt) is not int or ev_attempt != attempt_no:
        raise ValueError("Evidence attempt does not match")

    ev_artifact = _require_sha256(evidence["artifact"], "evidence artifact")
    if ev_artifact != recorded_artifact:
        raise ValueError("Evidence artifact does not match recorded attempt artifact")

    verifier = _require_identifier(evidence["verifier"], "verifier")

    raw_checks = evidence["checks"]
    if not isinstance(raw_checks, list) or not raw_checks:
        raise ValueError("evidence checks must be a non-empty list")
    normalized_checks = {}
    for item in raw_checks:
        if not isinstance(item, dict) or set(item.keys()) != CHECK_KEYS:
            raise ValueError("Each evidence check must have exact keys id, result, ref")
        check_id = _require_identifier(item["id"], "check id")
        if check_id in normalized_checks:
            raise ValueError("Duplicate evidence check: " + check_id)
        result = item["result"]
        if not isinstance(result, str) or result != "pass":
            raise ValueError("Evidence check result must be 'pass'")
        ref = _validate_ref(item["ref"], "check ref")
        normalized_checks[check_id] = {"id": check_id, "result": "pass", "ref": ref}

    if set(normalized_checks) != set(task_checks):
        raise ValueError("Evidence checks must exactly cover task checks")

    checks = [normalized_checks[cid] for cid in sorted(normalized_checks)]
    normalized = {
        "task": expected_task_id,
        "attempt": attempt_no,
        "artifact": recorded_artifact,
        "checks": checks,
        "verifier": verifier,
    }
    evidence_digest = hashlib.sha256(
        _canonical_json_bytes(normalized)
    ).hexdigest()
    return {
        "task": expected_task_id,
        "attempt": attempt_no,
        "artifact": recorded_artifact,
        "verifier": verifier,
        "checks": [dict(entry) for entry in checks],
        "evidence_digest": evidence_digest,
    }


def is_valid_stored_verification(task_id, task):
    """Return True iff *task* is validly verified with an intact, digest-verified
    Runtime V3 verification record on its latest attempt."""
    try:
        if not isinstance(task, dict) or task.get("status") != "verified":
            return False
        attempts = task.get("attempts")
        if not isinstance(attempts, list) or not attempts:
            return False
        latest = attempts[-1]
        if not isinstance(latest, dict):
            return False
        if latest.get("stale_input") or latest.get("invalidated_at_seq") is not None:
            return False
        ver = latest.get("verification")
        if not isinstance(ver, dict):
            return False
        if set(ver.keys()) != (EVIDENCE_KEYS | {"evidence_digest"}):
            return False
        stored_digest = _require_sha256(ver.get("evidence_digest"), "evidence_digest")
        recorded_artifact = _require_sha256(latest.get("artifact"), "recorded artifact")
        evidence_body = {key: ver[key] for key in EVIDENCE_KEYS}
        normalized = validate_evidence(
            task,
            len(attempts),
            recorded_artifact,
            evidence_body,
            task_id=task_id,
        )
        return normalized["evidence_digest"] == stored_digest
    except (ValueError, TypeError, KeyError):
        return False


# ---------------------------------------------------------------------------
# Invalidation scope
# ---------------------------------------------------------------------------


def affected(tasks, task_id):
    """Return sorted list of task_id and all transitive dependents (cycle-safe)."""
    if not isinstance(tasks, dict):
        raise ValueError("tasks must be a mapping")
    if not isinstance(task_id, str) or task_id not in tasks:
        raise ValueError("Unknown task")

    dependents = {}
    for tid, task in tasks.items():
        if not isinstance(tid, str):
            raise ValueError("Task IDs must be strings")
        if not isinstance(task, dict):
            raise ValueError("Invalid task record")
        deps = task.get("depends_on", [])
        if not isinstance(deps, list):
            raise ValueError("Invalid depends_on")
        dependents[tid] = []
    for tid, task in tasks.items():
        for dep in task.get("depends_on", []):
            if not isinstance(dep, str):
                raise ValueError("Invalid dependency id")
            if dep in dependents:
                dependents[dep].append(tid)

    result = set()
    stack = [task_id]
    while stack:
        current = stack.pop()
        if current in result:
            continue
        result.add(current)
        stack.extend(dependents.get(current, ()))
    return sorted(result)
