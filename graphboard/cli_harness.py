"""JSON CLI for trusted conductor operations and host configuration."""

from __future__ import annotations

import argparse
import inspect
import json
import sqlite3
import sys
from collections.abc import Callable

from . import db, harness, runner
from .harness_types import JsonObject
from .host_config import save_command

OPERATIONS: dict[str, Callable[..., JsonObject]] = {
    "start": harness.start_work,
    "plan": harness.plan_tasks,
    "prepare": harness.prepare_execution,
    "dispatch": runner.launch,
    "tick": runner.tick,
    "status": harness.status,
    "review": harness.review_result,
    "stop": harness.request_stop,
    "stopped": harness.confirm_stopped,
    "revise": harness.revise_work,
    "cancel": harness.cancel_work,
    "events": harness.read_events,
    "ack": harness.ack_events,
    "decision": harness.request_decision,
    "resolve": harness.resolve_decision,
    "finish": harness.finish_work,
}


def run(args: argparse.Namespace) -> int:
    from .cli import resolve_board

    conn = None
    try:
        board = resolve_board(args)
        conn = db.connect(board / "graph.db")
        if args.input == "-":
            payload = json.load(sys.stdin)
        else:
            with open(args.input, encoding="utf-8") as stream:
                payload = json.load(stream)
        if not isinstance(payload, dict):
            harness.fail("invalid_request", "input must be a JSON object")
        if args.operation == "configure-host":
            if set(payload) != {"argv"}:
                harness.fail("invalid_request", "configure-host requires only argv")
            destination = save_command(board, payload["argv"])
            result = {"configured": True, "path": str(destination)}
        else:
            fn = OPERATIONS[args.operation]
            if args.operation == "start":
                payload.setdefault("repo", str(board.resolve().parent))
            try:
                inspect.signature(fn).bind(conn, **payload)
            except TypeError as exc:
                harness.fail("invalid_request", str(exc))
            result = fn(conn, **payload)
        print(harness.encode({"ok": True, **result}))
        return 0
    except (harness.HarnessError, json.JSONDecodeError, OSError, sqlite3.Error) as exc:
        print(
            harness.encode(
                {
                    "ok": False,
                    "code": getattr(exc, "code", "invalid_request"),
                    "message": str(exc),
                    "retryable": getattr(exc, "retryable", False),
                }
            )
        )
        return 1
    finally:
        if conn is not None:
            conn.close()


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("harness", help="delegated work engine (structured JSON input/output)")
    actions = p.add_subparsers(dest="operation", required=True)
    for operation in [*OPERATIONS, "configure-host"]:
        action = actions.add_parser(
            operation,
            help=(OPERATIONS[operation].__doc__ or operation)
            if operation in OPERATIONS
            else "configure a trusted host bridge argv",
        )
        action.add_argument("--input", default="-", help="JSON request file, or - for stdin")
        action.set_defaults(fn=run)
