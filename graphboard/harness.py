"""Transactional harness engine. No model calls and no host-specific prompts.

Conductor operations are trusted control-plane operations. Workers authenticate
with an attempt capability issued by dispatch, never an agent-supplied owner.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import sys
from pathlib import Path

from .core import now_iso
from .gitutil import git_baseline
from .harness_artifacts import publish_artifacts, stage_artifacts, verify_artifacts
from .harness_support import (
    HarnessError as HarnessError,
)
from .harness_support import (
    attempt_dir,
    board_dir,
    contains,
    digest,
    encode,
    event,
    fail,
    get,
    identifier,
    paths,
    policy,
    positive,
    strings,
    text,
    transaction,
)
from .harness_types import JsonObject, TaskDefinition


def start_work(
    conn: sqlite3.Connection,
    request_id: str,
    goal: str,
    acceptance: list[str],
    authorization: JsonObject,
    repo: str | Path,
) -> JsonObject:
    text(request_id, "request_id")
    text(goal, "goal")
    strings(acceptance, "acceptance")
    pol = policy(authorization)
    root = Path(repo).expanduser().resolve()
    if not root.is_dir():
        fail("invalid_request", "repo must be an existing directory")
    fingerprint = digest(encode([goal, acceptance, pol, str(root)]))
    with transaction(conn):
        old = conn.execute("SELECT * FROM h_works WHERE request_id=?", (request_id,)).fetchone()
        if old:
            if old["request_hash"] != fingerprint:
                fail("idempotency_conflict", "request_id already used with different work")
            return {"work_id": old["id"], "revision": old["revision"], "state": old["state"]}
        wid = identifier("work")
        conn.execute(
            "INSERT INTO h_works(id,request_id,request_hash,goal,acceptance,policy,repo,state,created_at) "
            "VALUES(?,?,?,?,?,?,?,'active',?)",
            (
                wid,
                request_id,
                fingerprint,
                goal,
                encode(acceptance),
                encode(pol),
                str(root),
                now_iso(),
            ),
        )
        event(conn, wid, "work_started", {"goal": goal, "policy": pol})
        return {"work_id": wid, "revision": 1, "state": "active"}


def active(work: JsonObject) -> None:
    if work["state"] != "active":
        fail("work_paused", f"work is {work['state']}")


def plan_tasks(conn: sqlite3.Connection, work_id: str, tasks: list[JsonObject]) -> JsonObject:
    if not isinstance(tasks, list) or not tasks:
        fail("invalid_request", "tasks must be a nonempty list")
    with transaction(conn):
        work = get(conn, "h_works", work_id)
        active(work)
        pol = json.loads(work["policy"])
        existing = {
            r["name"]: dict(r)
            for r in conn.execute("SELECT * FROM h_tasks WHERE work_id=?", (work_id,))
        }
        names = {name: row["id"] for name, row in existing.items()}
        normalized, output, seen = [], {}, set()
        for task in tasks:
            if not isinstance(task, dict) or set(task) - {
                "name",
                "spec",
                "acceptance",
                "actions",
                "scope",
                "resources",
                "depends_on",
            }:
                fail("invalid_request", "invalid task object or unknown fields")
            name = text(task.get("name"), "name")
            if name in seen:
                fail("duplicate_task", f"duplicate task in request: {name}")
            seen.add(name)
            spec = text(task.get("spec"), "spec")
            criteria = strings(task.get("acceptance"), "acceptance")
            actions = strings(task.get("actions", ["read"]), "actions")
            scope = paths(task.get("scope", []))
            if set(actions) - set(pol["actions"]) or any(
                not any(contains(p, s) for p in pol["allowed_paths"]) for s in scope
            ):
                fail("outside_authorization", f"task exceeds work authorization: {name}")
            if "write" in actions and not scope:
                fail("invalid_scope", "write tasks require explicit scope")
            resources = strings(task.get("resources", []), "resources", nonempty=False)
            deps = strings(task.get("depends_on", []), "depends_on", nonempty=False)
            if name in existing:
                old = existing[name]
                old_deps = [
                    r[0]
                    for r in conn.execute(
                        "SELECT t.name FROM h_dependencies d "
                        "JOIN h_tasks t ON t.id=d.dependency_id WHERE d.task_id=?",
                        (old["id"],),
                    )
                ]
                if [spec, criteria, actions, scope, resources, sorted(deps)] != [
                    old["spec"],
                    json.loads(old["acceptance"]),
                    json.loads(old["actions"]),
                    json.loads(old["scope"]),
                    json.loads(old["resources"]),
                    sorted(old_deps),
                ]:
                    fail("idempotency_conflict", f"task already has a different contract: {name}")
                output[name] = old["id"]
                continue
            tid = identifier("task")
            names[name] = tid
            output[name] = tid
            normalized.append(
                TaskDefinition(
                    task_id=tid,
                    name=name,
                    spec=spec,
                    acceptance=tuple(criteria),
                    actions=tuple(actions),
                    scope=tuple(scope),
                    resources=tuple(resources),
                    depends_on=tuple(deps),
                )
            )
        # Validate the entire batch before inserting anything, including forward references.
        graph = {item.name: item.depends_on for item in normalized}
        visiting, visited = set(), set()

        def visit(name: str) -> None:
            if name in visiting:
                fail("dependency_cycle", "task dependencies contain a cycle")
            if name in visited:
                return
            visiting.add(name)
            for dep in graph.get(name, []):
                if dep not in names:
                    fail("missing_dependency", f"unknown dependency: {dep}")
                visit(dep)
            visiting.remove(name)
            visited.add(name)

        for name in graph:
            visit(name)
        for item in normalized:
            conn.execute(
                "INSERT INTO h_tasks(id,work_id,name,spec,acceptance,actions,scope,resources,state) "
                "VALUES(?,?,?,?,?,?,?,?,'pending')",
                (
                    item.task_id,
                    work_id,
                    item.name,
                    item.spec,
                    encode(item.acceptance),
                    encode(item.actions),
                    encode(item.scope),
                    encode(item.resources),
                ),
            )
        for item in normalized:
            conn.executemany(
                "INSERT INTO h_dependencies(task_id,dependency_id) VALUES(?,?)",
                [(item.task_id, names[dependency]) for dependency in item.depends_on],
            )
        if normalized:
            event(conn, work_id, "tasks_planned", {item.name: item.task_id for item in normalized})
        return {"tasks": output}


def authenticate(conn: sqlite3.Connection, token: str) -> tuple[JsonObject, JsonObject, JsonObject]:
    text(token, "attempt capability")
    row = conn.execute("SELECT * FROM h_attempts WHERE token_hash=?", (digest(token),)).fetchone()
    if not row:
        fail("unauthorized", "invalid attempt capability")
    attempt = dict(row)
    task = get(conn, "h_tasks", attempt["task_id"])
    work = get(conn, "h_works", task["work_id"])
    return attempt, task, work


def current(attempt: JsonObject, work: JsonObject) -> None:
    if attempt["revision"] != work["revision"] or work["state"] in ("canceled", "completed"):
        fail("stale_execution", "execution no longer belongs to the current work revision")
    if attempt["state"] not in ("queued", "running"):
        fail("execution_closed", f"execution is {attempt['state']}")


def dispatch(conn: sqlite3.Connection, task_id: str, request_id: str) -> JsonObject:
    text(request_id, "request_id")
    old = conn.execute("SELECT * FROM h_attempts WHERE request_id=?", (request_id,)).fetchone()
    if old is not None:
        if old["task_id"] != task_id:
            fail("idempotency_conflict", "request_id belongs to another task")
        return {"attempt_id": old["id"], "state": old["state"], "replayed": True}
    prepared_task = get(conn, "h_tasks", task_id)
    prepared_work = get(conn, "h_works", prepared_task["work_id"])
    active(prepared_work)
    baseline = git_baseline(prepared_work["repo"])
    inputs = manifests(conn, task_id)
    for item in inputs:
        verify_artifacts(item)
    with transaction(conn):
        old = conn.execute("SELECT * FROM h_attempts WHERE request_id=?", (request_id,)).fetchone()
        if old:
            if old["task_id"] != task_id:
                fail("idempotency_conflict", "request_id belongs to another task")
            return {"attempt_id": old["id"], "state": old["state"], "replayed": True}
        task = get(conn, "h_tasks", task_id)
        work = get(conn, "h_works", task["work_id"])
        active(work)
        if work["revision"] != prepared_work["revision"]:
            fail("revision_conflict", "work changed while preparing dispatch; restore status")
        if task["state"] != "pending":
            fail("task_not_ready", f"task is {task['state']}")
        deps = conn.execute(
            "SELECT t.* FROM h_dependencies d JOIN h_tasks t ON t.id=d.dependency_id "
            "WHERE d.task_id=?",
            (task_id,),
        ).fetchall()
        if any(d["state"] != "accepted" for d in deps):
            fail("dependencies_pending", "dependencies must have accepted results", True)
        if manifests(conn, task_id) != inputs:
            fail("dependencies_changed", "inputs changed while preparing dispatch", True)
        pol = json.loads(work["policy"])
        count = conn.execute(
            "SELECT COUNT(*) FROM h_attempts WHERE task_id=?", (task_id,)
        ).fetchone()[0]
        if count >= pol["max_attempts"]:
            fail("budget_exhausted", "task attempt budget exhausted; request a decision")
        live = conn.execute(
            "SELECT t.* FROM h_attempts a JOIN h_tasks t ON t.id=a.task_id "
            "WHERE a.host_stopped=0 AND a.state IN ('queued','running','submitted','cancel_requested')"
        ).fetchall()
        if sum(t["work_id"] == work["id"] for t in live) >= pol["max_parallel"]:
            fail("capacity_busy", "work parallel capacity exhausted", True)
        resources, scope = set(json.loads(task["resources"])), json.loads(task["scope"])
        for other in live:
            if resources & set(json.loads(other["resources"])):
                fail("resource_busy", "resource already reserved", True)
            if work["repo"] == get(conn, "h_works", other["work_id"])["repo"] and (
                "write" in json.loads(task["actions"]) or "write" in json.loads(other["actions"])
            ):
                if any(
                    contains(a, b) or contains(b, a)
                    for a in scope
                    for b in json.loads(other["scope"])
                ):
                    fail("scope_busy", "concurrent tasks have overlapping file scope", True)
        aid, token = identifier("attempt"), secrets.token_urlsafe(32)
        contract = {
            "goal": work["goal"],
            "work_acceptance": json.loads(work["acceptance"]),
            "task": {
                "name": task["name"],
                "spec": task["spec"],
                "acceptance": json.loads(task["acceptance"]),
            },
            "authorization": {
                "actions": json.loads(task["actions"]),
                "scope": json.loads(task["scope"]),
                "resources": json.loads(task["resources"]),
            },
            "repo": work["repo"],
            "inputs": inputs,
            "timeout_seconds": pol["timeout_seconds"],
        }
        previous = conn.execute(
            "SELECT id,revision,checkpoint FROM h_attempts WHERE task_id=? "
            "ORDER BY rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        contract["checkpoint_origin"] = (
            {"attempt_id": previous["id"], "revision": previous["revision"]} if previous else None
        )
        conn.execute(
            "INSERT INTO h_attempts(id,task_id,request_id,revision,token_hash,state,checkpoint,baseline,contract,created_at,updated_at) "
            "VALUES(?,?,?,?,?,'queued',?,?,?,?,?)",
            (
                aid,
                task_id,
                request_id,
                work["revision"],
                digest(token),
                previous["checkpoint"] if previous else "{}",
                encode(baseline),
                encode(contract),
                now_iso(),
                now_iso(),
            ),
        )
        conn.execute("UPDATE h_tasks SET state='executing' WHERE id=?", (task_id,))
        event(conn, work["id"], "dispatch_requested", {"task_id": task_id}, aid)
        # The capability is returned once and must be passed directly to the host,
        # never logged or placed in a public event. Lost capabilities can be revoked/retried.
        return {"attempt_id": aid, "state": "queued", "capability": token, "replayed": False}


def manifests(conn: sqlite3.Connection, task_id: str) -> list[JsonObject]:
    results = conn.execute(
        "SELECT r.id,r.payload,a.revision FROM h_dependencies d "
        "JOIN h_attempts a ON a.task_id=d.dependency_id AND a.state='accepted' "
        "JOIN h_results r ON r.attempt_id=a.id WHERE d.task_id=? ORDER BY r.id",
        (task_id,),
    ).fetchall()
    return [
        {"result_id": r["id"], "revision": r["revision"], **json.loads(r["payload"])}
        for r in results
    ]


def prepare_execution(conn: sqlite3.Connection, task_id: str, request_id: str) -> JsonObject:
    """Prepare a native host handoff with an isolated worker MCP connection."""
    result = dispatch(conn, task_id, request_id)
    if "capability" in result:
        token = result["capability"]
        result["packet"] = resume(conn, token)
        result["worker_mcp"] = {
            "command": [sys.executable, "-m", "graphboard.server"],
            "environment": {
                "GB_BOARD": str(board_dir(conn)),
                "GB_REPO": result["packet"]["repo"],
                "GB_HARNESS_ROLE": "worker",
                "GB_ATTEMPT_CAPABILITY": token,
            },
        }
    return result


def resume(conn: sqlite3.Connection, token: str) -> JsonObject:
    attempt, task, work = authenticate(conn, token)
    contract = json.loads(attempt["contract"])
    inputs = contract["inputs"]
    for item in inputs:
        verify_artifacts(item)
    wd = attempt_dir(conn, attempt["id"]) / "out"
    wd.mkdir(parents=True, exist_ok=True)
    return {
        "protocol": "graphboard.harness/v1",
        "work_id": work["id"],
        "task_id": task["id"],
        "attempt_id": attempt["id"],
        "revision": attempt["revision"],
        "current_revision": work["revision"],
        "state": attempt["state"],
        "work_state": work["state"],
        **contract,
        "workdir": str(wd),
        "baseline": json.loads(attempt["baseline"]),
        "checkpoint": json.loads(attempt["checkpoint"]),
        "events": read_events(conn, work["id"], attempt["id"], attempt_id=attempt["id"]),
    }


def started(conn: sqlite3.Connection, token: str, host_ref: str) -> JsonObject:
    text(host_ref, "host_ref")
    with transaction(conn):
        attempt, task, work = authenticate(conn, token)
        current(attempt, work)
        if attempt["state"] != "queued":
            fail("already_started", "attempt already claimed by a host")
        conn.execute(
            "UPDATE h_attempts SET state='running',host_ref=?,updated_at=? WHERE id=?",
            (host_ref, now_iso(), attempt["id"]),
        )
        event(conn, work["id"], "execution_started", {"host_ref": host_ref}, attempt["id"])
    return {"attempt_id": attempt["id"], "state": "running"}


def checkpoint(conn: sqlite3.Connection, token: str, value: JsonObject) -> JsonObject:
    if not isinstance(value, dict):
        fail("invalid_request", "checkpoint must be an object")
    with transaction(conn):
        attempt, task, work = authenticate(conn, token)
        current(attempt, work)
        conn.execute(
            "UPDATE h_attempts SET checkpoint=?,updated_at=? WHERE id=?",
            (encode(value), now_iso(), attempt["id"]),
        )
        event(conn, work["id"], "checkpoint_saved", {}, attempt["id"])
    return {"saved": True}


def _replayed_submission(
    conn: sqlite3.Connection,
    attempt: JsonObject,
    work: JsonObject,
    summary: str,
    artifacts: list[str],
    evidence: dict[str, str],
    limitations: list[str],
) -> JsonObject | None:
    prior = conn.execute("SELECT * FROM h_results WHERE attempt_id=?", (attempt["id"],)).fetchone()
    if prior is None:
        return None
    if (
        attempt["revision"] != work["revision"]
        or work["state"] == "canceled"
        or attempt["state"] not in ("submitted", "accepted")
    ):
        fail("stale_execution", "result belongs to an invalidated execution")
    payload = json.loads(prior["payload"])
    original = [
        payload["summary"],
        [item["source"] for item in payload["artifacts"]],
        payload["evidence"],
        payload["limitations"],
    ]
    if [summary, artifacts, evidence, limitations] != original:
        fail("idempotency_conflict", "attempt already submitted a different result")
    return {"result_id": prior["id"], "state": attempt["state"], "replayed": True}


def _validate_submission(
    attempt: JsonObject, task: JsonObject, work: JsonObject, evidence: dict[str, str]
) -> None:
    current(attempt, work)
    if attempt["state"] != "running":
        fail("not_started", "host must confirm startup before submission")
    if set(evidence) != set(json.loads(task["acceptance"])):
        fail("missing_evidence", "evidence must cover exactly the task acceptance criteria")


def submit_result(
    conn: sqlite3.Connection,
    token: str,
    summary: str,
    artifacts: list[str],
    evidence: dict[str, str],
    limitations: list[str] | None = None,
) -> JsonObject:
    text(summary, "summary")
    strings(artifacts, "artifacts")
    if not isinstance(evidence, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) or not value.strip()
        for key, value in evidence.items()
    ):
        fail("invalid_request", "evidence must map acceptance criteria to nonempty descriptions")
    limitations = [] if limitations is None else limitations
    strings(limitations, "limitations", nonempty=False)
    attempt, task, work = authenticate(conn, token)
    replay = _replayed_submission(conn, attempt, work, summary, artifacts, evidence, limitations)
    if replay is not None:
        return replay
    _validate_submission(attempt, task, work, evidence)
    # Copy/hash/fsync outside the database lock. Revalidate execution identity and
    # revision after staging so a concurrent cancel/revise cannot commit stale work.
    with stage_artifacts(
        artifacts, Path(work["repo"]), attempt_dir(conn, attempt["id"]), json.loads(task["scope"])
    ) as staged:
        manifest = publish_artifacts(staged)
        with transaction(conn):
            attempt, task, work = authenticate(conn, token)
            replay = _replayed_submission(
                conn, attempt, work, summary, artifacts, evidence, limitations
            )
            if replay is not None:
                return replay
            _validate_submission(attempt, task, work, evidence)
            result_id = identifier("result")
            payload = {
                "summary": summary,
                "artifacts": manifest,
                "evidence": evidence,
                "limitations": limitations,
            }
            conn.execute(
                "INSERT INTO h_results(id,attempt_id,payload,review,created_at) VALUES(?,?,?,NULL,?)",
                (result_id, attempt["id"], encode(payload), now_iso()),
            )
            conn.execute(
                "UPDATE h_attempts SET state='submitted',updated_at=? WHERE id=?",
                (now_iso(), attempt["id"]),
            )
            conn.execute("UPDATE h_tasks SET state='submitted' WHERE id=?", (task["id"],))
            event(conn, work["id"], "result_submitted", {"result_id": result_id}, attempt["id"])
    return {"result_id": result_id, "state": "submitted", "replayed": False}


def review_result(
    conn: sqlite3.Connection, result_id: str, accepted: bool, rationale: str
) -> JsonObject:
    if type(accepted) is not bool:
        fail("invalid_request", "accepted must be boolean")
    text(rationale, "rationale")
    prepared_result = get(conn, "h_results", result_id)
    verify_artifacts(json.loads(prepared_result["payload"]))
    with transaction(conn):
        result = get(conn, "h_results", result_id)
        attempt = get(conn, "h_attempts", result["attempt_id"])
        task = get(conn, "h_tasks", attempt["task_id"])
        work = get(conn, "h_works", task["work_id"])
        active(work)
        if attempt["revision"] != work["revision"]:
            fail("stale_execution", "cannot review an old revision")
        verdict = {"accepted": accepted, "rationale": rationale}
        if result["review"]:
            if json.loads(result["review"]) != verdict:
                fail("idempotency_conflict", "result already reviewed differently")
            return {"result_id": result_id, **verdict}
        if attempt["state"] != "submitted":
            fail("result_not_ready", "only submitted results can be reviewed")
        if not attempt["host_stopped"]:
            fail("host_still_running", "host must confirm completion before result review")
        conn.execute("UPDATE h_results SET review=? WHERE id=?", (encode(verdict), result_id))
        conn.execute(
            "UPDATE h_attempts SET state=?,updated_at=? WHERE id=?",
            ("accepted" if accepted else "rejected", now_iso(), attempt["id"]),
        )
        conn.execute(
            "UPDATE h_tasks SET state=? WHERE id=?",
            ("accepted" if accepted else "pending", task["id"]),
        )
        event(
            conn, work["id"], "result_reviewed", {"result_id": result_id, **verdict}, attempt["id"]
        )
    return {"result_id": result_id, **verdict}


def request_stop(conn: sqlite3.Connection, attempt_id: str, reason: str) -> JsonObject:
    text(reason, "reason")
    with transaction(conn):
        attempt = get(conn, "h_attempts", attempt_id)
        task = get(conn, "h_tasks", attempt["task_id"])
        if attempt["host_stopped"] or attempt["state"] not in (
            "queued",
            "running",
            "submitted",
            "cancel_requested",
        ):
            fail("execution_closed", "only live executions can be stopped")
        conn.execute(
            "UPDATE h_attempts SET state='cancel_requested',updated_at=? WHERE id=?",
            (now_iso(), attempt_id),
        )
        event(conn, task["work_id"], "stop_requested", {"reason": reason}, attempt_id)
    return {"state": "cancel_requested"}


def host_finished(
    conn: sqlite3.Connection, token: str, reason: str, successful: bool = False
) -> JsonObject:
    """Host confirms its execution has stopped. Resource reservations end here."""
    attempt, _, _ = authenticate(conn, token)
    return confirm_stopped(conn, attempt["id"], reason, successful)


def confirm_stopped(
    conn: sqlite3.Connection, attempt_id: str, reason: str, successful: bool = False
) -> JsonObject:
    """Trusted host/conductor recovery channel; never exposed to worker tools."""
    text(reason, "reason")
    if type(successful) is not bool:
        fail("invalid_request", "successful must be boolean")
    with transaction(conn):
        attempt = get(conn, "h_attempts", attempt_id)
        task = get(conn, "h_tasks", attempt["task_id"])
        work = get(conn, "h_works", task["work_id"])
        if attempt["host_stopped"] and attempt["state"] in (
            "accepted",
            "rejected",
            "failed",
            "canceled",
        ):
            return {"state": attempt["state"]}
        if successful and attempt["state"] in ("running", "submitted"):
            conn.execute(
                "UPDATE h_attempts SET host_stopped=1,updated_at=? WHERE id=?",
                (now_iso(), attempt["id"]),
            )
            event(conn, work["id"], "host_completed", {"reason": reason}, attempt["id"])
            return {"state": attempt["state"], "host_stopped": True}
        state = "canceled" if attempt["state"] == "cancel_requested" else "failed"
        conn.execute(
            "UPDATE h_attempts SET state=?,host_stopped=1,updated_at=? WHERE id=?",
            (state, now_iso(), attempt["id"]),
        )
        conn.execute("UPDATE h_tasks SET state='pending' WHERE id=?", (task["id"],))
        event(
            conn, work["id"], "execution_stopped", {"state": state, "reason": reason}, attempt["id"]
        )
    return {"state": state}


def cancel_work(conn: sqlite3.Connection, work_id: str, reason: str) -> JsonObject:
    text(reason, "reason")
    with transaction(conn):
        work = get(conn, "h_works", work_id)
        if work["state"] == "completed":
            fail("work_closed", "completed work cannot be canceled")
        conn.execute("UPDATE h_works SET state='canceled' WHERE id=?", (work_id,))
        conn.execute(
            "UPDATE h_attempts SET state='cancel_requested' WHERE host_stopped=0 "
            "AND task_id IN (SELECT id FROM h_tasks WHERE work_id=?) "
            "AND state IN ('queued','running','submitted')",
            (work_id,),
        )
        event(conn, work_id, "work_canceled", {"reason": reason})
    return {"state": "canceled"}


def revise_work(
    conn: sqlite3.Connection,
    work_id: str,
    goal: str,
    acceptance: list[str],
    authorization: JsonObject,
    reason: str,
    expected_revision: int,
    task_updates: JsonObject | None = None,
) -> JsonObject:
    text(goal, "goal")
    strings(acceptance, "acceptance")
    text(reason, "reason")
    pol = policy(authorization)
    positive(expected_revision, "expected_revision")
    if task_updates is None:
        task_updates = {}
    if not isinstance(task_updates, dict):
        fail("invalid_request", "task_updates must map task names to spec/acceptance updates")
    with transaction(conn):
        work = get(conn, "h_works", work_id)
        if work["state"] in ("completed", "canceled"):
            fail("work_closed", "closed work requires a new delegation")
        if work["revision"] != expected_revision:
            fail("revision_conflict", "work revision changed; restore status before revising")
        # Conservative invalidation: all prior results require fresh execution/review.
        task_rows = conn.execute("SELECT * FROM h_tasks WHERE work_id=?", (work_id,)).fetchall()
        if set(task_updates) - {t["name"] for t in task_rows}:
            fail("invalid_request", "task_updates references unknown tasks")
        for task in task_rows:
            if set(json.loads(task["actions"])) - set(pol["actions"]) or any(
                not any(contains(p, s) for p in pol["allowed_paths"])
                for s in json.loads(task["scope"])
            ):
                fail(
                    "outside_authorization", "new policy excludes existing tasks; create a new work"
                )
            if task["name"] in task_updates:
                update = task_updates[task["name"]]
                if not isinstance(update, dict) or set(update) != {"spec", "acceptance"}:
                    fail("invalid_request", "each task update requires spec and acceptance")
                text(update["spec"], "spec")
                strings(update["acceptance"], "acceptance")
                conn.execute(
                    "UPDATE h_tasks SET spec=?,acceptance=? WHERE id=?",
                    (update["spec"], encode(update["acceptance"]), task["id"]),
                )
        conn.execute(
            "UPDATE h_works SET goal=?,acceptance=?,policy=?,revision=revision+1 WHERE id=?",
            (goal, encode(acceptance), encode(pol), work_id),
        )
        conn.execute(
            "UPDATE h_attempts SET state=CASE WHEN host_stopped=0 AND state IN ('queued','running','submitted','cancel_requested') "
            "THEN 'cancel_requested' ELSE 'rejected' END WHERE task_id IN "
            "(SELECT id FROM h_tasks WHERE work_id=?) AND state NOT IN ('failed','canceled')",
            (work_id,),
        )
        conn.execute("UPDATE h_tasks SET state='pending' WHERE work_id=?", (work_id,))
        event(conn, work_id, "work_revised", {"revision": work["revision"] + 1, "reason": reason})
    return {"revision": work["revision"] + 1}


def read_events(
    conn: sqlite3.Connection,
    work_id: str,
    consumer: str = "conductor",
    after: int | None = None,
    attempt_id: str | None = None,
    limit: int = 100,
) -> JsonObject:
    get(conn, "h_works", work_id)
    if type(limit) is not int or not 1 <= limit <= 100:
        fail("invalid_request", "limit must be between 1 and 100")
    if after is None:
        row = conn.execute(
            "SELECT cursor FROM h_cursors WHERE work_id=? AND consumer=?", (work_id, consumer)
        ).fetchone()
        after = row[0] if row else 0
    if type(after) is not int or after < 0:
        fail("invalid_request", "after must be a nonnegative event cursor")
    query = "SELECT * FROM h_events WHERE work_id=? AND id>?"
    args = [work_id, after]
    if attempt_id:
        query += " AND (attempt_id IS NULL OR attempt_id=?)"
        args.append(attempt_id)
    rows = conn.execute(query + " ORDER BY id LIMIT ?", [*args, limit]).fetchall()
    events = [
        {
            "id": r["id"],
            "kind": r["kind"],
            "attempt_id": r["attempt_id"],
            "payload": json.loads(r["payload"]),
        }
        for r in rows
    ]
    return {"events": events, "cursor": rows[-1]["id"] if rows else after}


def ack_events(
    conn: sqlite3.Connection,
    work_id: str,
    consumer: str,
    cursor: int,
    attempt_id: str | None = None,
) -> JsonObject:
    text(consumer, "consumer")
    if type(cursor) is not int or cursor < 0:
        fail("invalid_request", "cursor must be a nonnegative integer")
    with transaction(conn):
        get(conn, "h_works", work_id)
        row = conn.execute(
            "SELECT * FROM h_events WHERE id=? AND work_id=?", (cursor, work_id)
        ).fetchone()
        if cursor and (row is None or (attempt_id and row["attempt_id"] not in (None, attempt_id))):
            fail("invalid_cursor", "cursor is not a visible work event")
        conn.execute(
            "INSERT INTO h_cursors VALUES(?,?,?) ON CONFLICT(work_id,consumer) "
            "DO UPDATE SET cursor=MAX(cursor,excluded.cursor)",
            (work_id, consumer, cursor),
        )
    return {"acknowledged": cursor}


def request_decision(
    conn: sqlite3.Connection, work_id: str, question: str, options: list[str], recommendation: str
) -> JsonObject:
    text(question, "question")
    strings(options, "options")
    text(recommendation, "recommendation")
    if len(options) < 2 or recommendation not in options:
        fail("invalid_request", "provide at least two options and recommend one of them")
    with transaction(conn):
        work = get(conn, "h_works", work_id)
        if work["state"] not in ("active", "awaiting_decision"):
            fail("work_closed", "work is closed")
        did = identifier("decision")
        conn.execute(
            "INSERT INTO h_decisions VALUES(?,?,?,?,?,'open',NULL)",
            (did, work_id, question, encode(options), recommendation),
        )
        conn.execute("UPDATE h_works SET state='awaiting_decision' WHERE id=?", (work_id,))
        event(
            conn,
            work_id,
            "decision_requested",
            {"decision_id": did, "question": question, "options": options},
        )
    return {"decision_id": did}


def resolve_decision(
    conn: sqlite3.Connection, decision_id: str, choice: str, rationale: str
) -> JsonObject:
    text(rationale, "rationale")
    with transaction(conn):
        decision = get(conn, "h_decisions", decision_id)
        work = get(conn, "h_works", decision["work_id"])
        if work["state"] in ("completed", "canceled"):
            fail("work_closed", "cannot resolve a decision on closed work")
        if choice not in json.loads(decision["options"]):
            fail("invalid_request", "choice must be a offered option")
        resolution = encode({"choice": choice, "rationale": rationale})
        if decision["state"] == "resolved":
            if decision["resolution"] != resolution:
                fail("idempotency_conflict", "decision already resolved differently")
            return {"resolved": True}
        conn.execute(
            "UPDATE h_decisions SET state='resolved',resolution=? WHERE id=?",
            (resolution, decision_id),
        )
        if not conn.execute(
            "SELECT 1 FROM h_decisions WHERE work_id=? AND state='open'", (decision["work_id"],)
        ).fetchone():
            conn.execute(
                "UPDATE h_works SET state='active' WHERE id=? AND state='awaiting_decision'",
                (decision["work_id"],),
            )
        event(
            conn,
            decision["work_id"],
            "decision_resolved",
            {"decision_id": decision_id, "choice": choice, "rationale": rationale},
        )
    return {"resolved": True}


def status(conn: sqlite3.Connection, work_id: str) -> JsonObject:
    work = get(conn, "h_works", work_id)
    for field in ("acceptance", "policy", "delivery"):
        work[field] = json.loads(work[field]) if work[field] else None
    tasks = [
        dict(r)
        for r in conn.execute("SELECT * FROM h_tasks WHERE work_id=? ORDER BY rowid", (work_id,))
    ]
    for task in tasks:
        for field in ("acceptance", "actions", "scope", "resources"):
            task[field] = json.loads(task[field])
        task["depends_on"] = [
            r[0]
            for r in conn.execute(
                "SELECT dependency_id FROM h_dependencies WHERE task_id=?", (task["id"],)
            )
        ]
        task["attempts"] = [
            dict(r)
            for r in conn.execute(
                "SELECT id,revision,state,host_ref,host_stopped,checkpoint,baseline,contract,updated_at "
                "FROM h_attempts WHERE task_id=? ORDER BY rowid",
                (task["id"],),
            )
        ]
        for attempt in task["attempts"]:
            for field in ("checkpoint", "baseline", "contract"):
                attempt[field] = json.loads(attempt[field])
        task["results"] = [
            {
                "id": r["id"],
                "attempt_id": r["attempt_id"],
                "payload": json.loads(r["payload"]),
                "review": json.loads(r["review"]) if r["review"] else None,
            }
            for r in conn.execute(
                "SELECT r.* FROM h_results r JOIN h_attempts a ON a.id=r.attempt_id WHERE a.task_id=?",
                (task["id"],),
            )
        ]
    decisions = [
        dict(r) for r in conn.execute("SELECT * FROM h_decisions WHERE work_id=?", (work_id,))
    ]
    # Idempotency fingerprints and capability hashes are not part of public status.
    work.pop("request_hash")
    return {"work": work, "tasks": tasks, "decisions": decisions}


def _accepted_results(
    conn: sqlite3.Connection, work_id: str, revision: int
) -> dict[str, JsonObject]:
    rows = conn.execute(
        "SELECT r.* FROM h_results r JOIN h_attempts a ON a.id=r.attempt_id "
        "JOIN h_tasks t ON t.id=a.task_id WHERE t.work_id=? AND a.state='accepted' AND a.revision=?",
        (work_id, revision),
    )
    return {row["id"]: json.loads(row["payload"]) for row in rows}


def finish_work(
    conn: sqlite3.Connection, work_id: str, summary: str, evidence: dict[str, list[str]]
) -> JsonObject:
    text(summary, "summary")
    prepared_work = get(conn, "h_works", work_id)
    prepared_tasks = conn.execute(
        "SELECT state FROM h_tasks WHERE work_id=?", (work_id,)
    ).fetchall()
    if not prepared_tasks or any(task["state"] != "accepted" for task in prepared_tasks):
        fail("work_not_ready", "every task must have an accepted result before delivery")
    prepared_results = _accepted_results(conn, work_id, prepared_work["revision"])
    if not isinstance(evidence, dict):
        fail("missing_evidence", "delivery evidence must be an object")
    for refs in evidence.values():
        strings(refs, "delivery result references")
        for result_id in refs:
            if result_id not in prepared_results:
                fail("invalid_evidence", "delivery must reference current accepted results")
            verify_artifacts(prepared_results[result_id])
    with transaction(conn):
        work = get(conn, "h_works", work_id)
        delivery = {"summary": summary, "evidence": evidence}
        if work["state"] == "completed" and json.loads(work["delivery"]) == delivery:
            return {"state": "completed"}
        active(work)
        tasks = conn.execute("SELECT * FROM h_tasks WHERE work_id=?", (work_id,)).fetchall()
        if not tasks or any(t["state"] != "accepted" for t in tasks):
            fail("work_not_ready", "every task must have an accepted result before delivery")
        if not isinstance(evidence, dict) or set(evidence) != set(json.loads(work["acceptance"])):
            fail("missing_evidence", "delivery must cover all work acceptance criteria")
        valid_results = _accepted_results(conn, work_id, work["revision"])
        for refs in evidence.values():
            strings(refs, "delivery result references")
            for rid in refs:
                if rid not in valid_results:
                    fail("invalid_evidence", "delivery must reference current accepted results")
        conn.execute(
            "UPDATE h_works SET state='completed',delivery=? WHERE id=?",
            (encode(delivery), work_id),
        )
        event(conn, work_id, "work_completed", delivery)
    return {"state": "completed"}
