"""Durable process bridge: JSON task packet on stdin, JSON result on stdout.

The configured command is trusted host configuration, not model-supplied code.
Host implementations must enforce the task's tool/filesystem authorization.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import db, harness
from .harness_types import HostResult, JsonObject
from .host_config import load_command

RESULT_LIMIT = 1024 * 1024
LOGGER = logging.getLogger(__name__)


class BridgeInterrupted(Exception):
    """The supervisor received a termination request."""


def command(conn: sqlite3.Connection | None = None) -> list[str]:
    if os.name != "posix":
        harness.fail("host_unavailable", "the process bridge requires POSIX process groups")
    return load_command(harness.board_dir(conn) if conn is not None else None)


def terminate(proc: subprocess.Popen[bytes]) -> None:
    """Stop the dedicated host process group, including non-detached children."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        proc.wait()
        return
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        proc.poll()
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def run_attempt(board: str | Path, token: str, argv: list[str]) -> JsonObject:
    conn = db.connect(Path(board) / "graph.db")
    proc = None
    claimed = False
    terminated = False

    def stop_host() -> None:
        nonlocal terminated
        if proc is not None and not terminated:
            terminate(proc)
            terminated = True

    try:
        harness.started(conn, token, f"bridge:{os.getpid()}")
        claimed = True
        packet = harness.resume(conn, token)
        directory = Path(packet["workdir"]).parent
        packet_path = directory / "packet.json"
        packet_path.write_text(harness.encode(packet), encoding="utf-8")
        env = os.environ.copy()
        env.update(
            GB_BOARD=str(Path(board).resolve()),
            GB_REPO=packet["repo"],
            GB_ATTEMPT_CAPABILITY=token,
            GB_HARNESS_ROLE="worker",
        )
        with (
            packet_path.open("rb") as stdin,
            (directory / "host-result.json").open("wb") as output,
            (directory / "host-stderr.log").open("wb") as errors,
        ):
            proc = subprocess.Popen(
                argv,
                cwd=packet["repo"],
                env=env,
                stdin=stdin,
                stdout=output,
                stderr=errors,
                start_new_session=True,
            )
            deadline = time.monotonic() + packet["timeout_seconds"]
            reason = None
            while proc.poll() is None:
                attempt, _, _ = harness.authenticate(conn, token)
                if attempt["state"] == "cancel_requested":
                    reason = "cancellation requested"
                    break
                if time.monotonic() >= deadline:
                    reason = "host execution timed out"
                    break
                if (directory / "host-result.json").stat().st_size > RESULT_LIMIT:
                    reason = "host result exceeded size limit"
                    break
                time.sleep(0.1)
            stop_host()
            attempt, _, _ = harness.authenticate(conn, token)
            if reason or proc.returncode or attempt["state"] == "cancel_requested":
                return harness.host_finished(conn, token, reason or f"host exit: {proc.returncode}")
        if (directory / "host-result.json").stat().st_size > RESULT_LIMIT:
            harness.fail("invalid_result", "host result exceeded size limit")
        result = HostResult.parse(
            json.loads((directory / "host-result.json").read_text(encoding="utf-8"))
        )
        harness.host_finished(conn, token, "host exited successfully", successful=True)
        return harness.submit_result(conn, token, **result.as_request())
    except harness.HarnessError as exc:
        if not claimed:
            # Another runner won startup; never mark its execution failed.
            raise
        stop_host()
        return harness.host_finished(conn, token, f"{exc.code}: {exc}")
    except (OSError, json.JSONDecodeError, UnicodeDecodeError, BridgeInterrupted) as exc:
        if claimed:
            stop_host()
            return harness.host_finished(conn, token, f"host failure: {exc}")
        raise
    except Exception:
        # Programming/storage errors must retain their traceback, rather than
        # being reported as malformed host output. Cleanup still owns the child.
        LOGGER.exception("unexpected bridge failure")
        stop_host()
        if claimed:
            harness.host_finished(conn, token, "unexpected bridge failure; inspect supervisor log")
        raise
    finally:
        stop_host()
        conn.close()


def launch(conn: sqlite3.Connection, task_id: str, request_id: str) -> JsonObject:
    """Persist an attempt before starting the detached bridge. Replay never spawns twice."""
    argv = command(conn)  # Validate availability before reserving capacity.
    result = harness.dispatch(conn, task_id, request_id)
    token = result.pop("capability", None)
    if token is None:
        return result
    env = os.environ.copy()
    env["GB_ATTEMPT_CAPABILITY"] = token
    env["GB_RUNNER_COMMAND"] = json.dumps(argv)
    board = harness.board_dir(conn)
    directory = harness.attempt_dir(conn, result["attempt_id"])
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with (directory / "bridge.log").open("ab") as log:
            process = subprocess.Popen(
                [sys.executable, "-m", "graphboard.runner", "--board", str(board)],
                cwd=str(Path(__file__).resolve().parent.parent),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                start_new_session=True,
            )
    except OSError as exc:
        harness.host_finished(conn, token, f"could not launch host: {exc}")
        harness.fail("host_failed", "could not launch host bridge")
    threading.Thread(
        target=process.wait, name=f"gb-reap-{result['attempt_id']}", daemon=True
    ).start()
    return result


def tick(conn: sqlite3.Connection, work_id: str) -> JsonObject:
    """Launch ready tasks without model polling; never accept results automatically."""
    snapshot = harness.status(conn, work_id)
    launched, waiting = [], []
    if snapshot["work"]["state"] != "active":
        return {"launched": [], "state": snapshot["work"]["state"]}
    command(conn)
    for task in snapshot["tasks"]:
        if task["state"] != "pending":
            continue
        try:
            result = launch(conn, task["id"], harness.identifier("dispatch"))
            launched.append(result)
        except harness.HarnessError as exc:
            if exc.code not in {
                "capacity_busy",
                "resource_busy",
                "scope_busy",
                "dependencies_pending",
                "budget_exhausted",
                "task_not_ready",
            }:
                raise
            waiting.append({"task_id": task["id"], "code": exc.code})
    return {"launched": launched, "waiting": waiting}


def _interrupt(signum: int, frame: object) -> None:
    raise BridgeInterrupted(f"bridge received signal {signum}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", required=True)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        result = run_attempt(args.board, os.environ.get("GB_ATTEMPT_CAPABILITY", ""), command())
        print(harness.encode(result))
    except harness.HarnessError as exc:
        print(harness.encode({"ok": False, "code": exc.code, "message": str(exc)}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
