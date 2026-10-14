"""Structured MCP interfaces with separate conductor and attempt-scoped workers."""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from mcp.server.mcpserver import MCPServer

from . import harness, runner
from .core import GbError
from .harness_types import JsonObject

LOGGER = logging.getLogger(__name__)


class HarnessInfrastructure(Protocol):
    def conn(self) -> sqlite3.Connection: ...
    def repo(self) -> Path: ...


def register(server: MCPServer, infra: HarnessInfrastructure, role: str = "conductor") -> None:
    if role not in ("conductor", "worker"):
        raise ValueError("harness role must be conductor or worker")

    def call(fn: Callable[[sqlite3.Connection], JsonObject]) -> JsonObject:
        conn = None
        try:
            conn = infra.conn()
            return {"ok": True, **fn(conn)}
        except harness.HarnessError as exc:
            return {"ok": False, "code": exc.code, "message": str(exc), "retryable": exc.retryable}
        except GbError as exc:
            return {
                "ok": False,
                "code": "configuration_error",
                "message": str(exc),
                "retryable": False,
            }
        except OSError:
            LOGGER.exception("harness storage access failed")
            return {
                "ok": False,
                "code": "storage_error",
                "message": "could not access harness storage",
                "retryable": False,
            }
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                return {
                    "ok": False,
                    "code": "database_busy",
                    "message": "database busy; retry",
                    "retryable": True,
                }
            raise
        finally:
            if conn is not None:
                conn.close()

    if role == "worker":
        token = os.environ.get("GB_ATTEMPT_CAPABILITY", "")
        if not token:
            raise ValueError("worker MCP requires GB_ATTEMPT_CAPABILITY")

        @server.tool(
            description="Restore your assigned execution contract, inputs, checkpoint and unacknowledged events."
        )
        def gbh_resume() -> JsonObject:
            return call(lambda c: harness.resume(c, token))

        @server.tool(
            description="Persist structured recovery information for your execution. Does not acknowledge messages."
        )
        def gbh_checkpoint(value: JsonObject) -> JsonObject:
            return call(lambda c: harness.checkpoint(c, token, value))

        @server.tool(
            description="Submit artifact paths and evidence keyed by task acceptance criteria. Submission awaits host completion and review."
        )
        def gbh_submit(
            summary: str,
            artifacts: list[str],
            evidence: dict[str, str],
            limitations: list[str] | None = None,
        ) -> JsonObject:
            return call(
                lambda c: harness.submit_result(c, token, summary, artifacts, evidence, limitations)
            )

        @server.tool(
            description="Acknowledge an event cursor after incorporating the events. Resume does not consume events."
        )
        def gbh_ack(cursor: int) -> JsonObject:
            def run(c: sqlite3.Connection) -> JsonObject:
                attempt, _, work = harness.authenticate(c, token)
                return harness.ack_events(c, work["id"], attempt["id"], cursor, attempt["id"])

            return call(run)

        return

    @server.tool(
        description="Start delegated work within user-authorized scope. policy: allowed_paths, actions(read/write/test), max_parallel, max_attempts, timeout_seconds. request_id is idempotent."
    )
    def gba_harness_start(
        request_id: str, goal: str, acceptance: list[str], policy: JsonObject
    ) -> JsonObject:
        return call(
            lambda c: harness.start_work(c, request_id, goal, acceptance, policy, infra.repo())
        )

    @server.tool(
        description="Save task contracts and explicit dependencies. Tasks: name, spec, acceptance, actions, scope, resources, depends_on(task names)."
    )
    def gba_harness_plan(work_id: str, tasks: list[JsonObject]) -> JsonObject:
        return call(lambda c: harness.plan_tasks(c, work_id, tasks))

    @server.tool(
        description="Dispatch through a configured GB_RUNNER_COMMAND bridge, or prepare a capability and packet for a native host. Native capabilities must go to host configuration, not public logs."
    )
    def gba_harness_dispatch(task_id: str, request_id: str, native: bool = False) -> JsonObject:
        def run(c: sqlite3.Connection) -> JsonObject:
            if not native:
                return runner.launch(c, task_id, request_id)
            return harness.prepare_execution(c, task_id, request_id)

        return call(run)

    @server.tool(
        description="Dispatch currently ready tasks using the configured bridge. Does not review or accept results."
    )
    def gba_harness_tick(work_id: str) -> JsonObject:
        return call(lambda c: runner.tick(c, work_id))

    @server.tool(
        description="Restore delegated work: contracts, execution states, submitted artifacts, reviews and decisions. No event acknowledgment."
    )
    def gba_harness_status(work_id: str) -> JsonObject:
        return call(lambda c: harness.status(c, work_id))

    @server.tool(
        description="Read replayable work events after a cursor. Reading never marks them consumed."
    )
    def gba_harness_events(
        work_id: str, after: int = -1, limit: int = 100, consumer: str = "conductor"
    ) -> JsonObject:
        return call(
            lambda c: harness.read_events(
                c, work_id, consumer, after=None if after == -1 else after, limit=limit
            )
        )

    @server.tool(
        description="Acknowledge events after handling them. Use a stable consumer name across director restarts."
    )
    def gba_harness_ack(work_id: str, cursor: int, consumer: str = "conductor") -> JsonObject:
        return call(lambda c: harness.ack_events(c, work_id, consumer, cursor))

    @server.tool(
        description="Accept or reject a submitted result with review rationale. Requires stopped host and unchanged artifact snapshots. Rejection enables bounded rework."
    )
    def gba_harness_review(result_id: str, accepted: bool, rationale: str) -> JsonObject:
        return call(lambda c: harness.review_result(c, result_id, accepted, rationale))

    @server.tool(
        description="Request execution cancellation. Resources remain reserved until host confirms it has stopped."
    )
    def gba_harness_stop(attempt_id: str, reason: str) -> JsonObject:
        return call(lambda c: harness.request_stop(c, attempt_id, reason))

    @server.tool(
        description="Native-host integration: confirm startup using the capability returned by dispatch. Do not call without an actual host instance."
    )
    def gba_harness_started(capability: str, host_ref: str) -> JsonObject:
        return call(lambda c: harness.started(c, capability, host_ref))

    @server.tool(
        description="Trusted native host/recovery: confirm the execution has actually stopped. successful=true permits review; false fails/retries it. This does not stop a process."
    )
    def gba_harness_stopped(attempt_id: str, reason: str, successful: bool = False) -> JsonObject:
        return call(lambda c: harness.confirm_stopped(c, attempt_id, reason, successful))

    @server.tool(
        description="Revise goal, acceptance and policy on user instruction. Invalidate all previous results and request stopping existing executions."
    )
    def gba_harness_revise(
        work_id: str,
        goal: str,
        acceptance: list[str],
        policy: JsonObject,
        reason: str,
        expected_revision: int,
        task_updates: JsonObject | None = None,
    ) -> JsonObject:
        return call(
            lambda c: harness.revise_work(
                c, work_id, goal, acceptance, policy, reason, expected_revision, task_updates
            )
        )

    @server.tool(
        description="Cancel delegated work on user instruction. Live executions retain resources until stop confirmation."
    )
    def gba_harness_cancel(work_id: str, reason: str) -> JsonObject:
        return call(lambda c: harness.cancel_work(c, work_id, reason))

    @server.tool(
        description="Escalate a concrete decision with alternatives and recommendation. Pause further dispatch until all decisions are resolved."
    )
    def gba_harness_decision(
        work_id: str, question: str, options: list[str], recommendation: str
    ) -> JsonObject:
        return call(
            lambda c: harness.request_decision(c, work_id, question, options, recommendation)
        )

    @server.tool(
        description="Record the user's decision and rationale. Resolving a decision does not expand authorization; revise the work explicitly if needed."
    )
    def gba_harness_resolve(decision_id: str, choice: str, rationale: str) -> JsonObject:
        return call(lambda c: harness.resolve_decision(c, decision_id, choice, rationale))

    @server.tool(
        description="Deliver work after every component has an accepted result. evidence maps each work acceptance criterion to current accepted result IDs."
    )
    def gba_harness_finish(
        work_id: str, summary: str, evidence: dict[str, list[str]]
    ) -> JsonObject:
        return call(lambda c: harness.finish_work(c, work_id, summary, evidence))
