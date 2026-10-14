import asyncio
import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from graphboard import cli, db, host_config, runner, tools_harness
from graphboard import harness as h


@pytest.fixture
def engine(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    c = db.connect(repo / ".board" / "graph.db")
    yield c, repo
    c.close()


def work(engine, **overrides):
    c, repo = engine
    pol = {
        "actions": ["read", "write", "test"],
        "allowed_paths": ["src", "reports"],
        "max_parallel": 2,
        "max_attempts": 3,
        "timeout_seconds": 10,
    }
    pol.update(overrides)
    return h.start_work(
        c, h.identifier("request"), "implement and verify", ["delivered"], pol, repo
    )["work_id"]


def task(name="a", **overrides):
    value = {"name": name, "spec": f"produce {name}", "acceptance": ["verified"]}
    value.update(overrides)
    return value


def launch(c, tid):
    a = h.dispatch(c, tid, h.identifier("dispatch"))
    h.started(c, a["capability"], "native:test")
    return a


def submit(c, attempt, content="valid result"):
    token = attempt["capability"]
    packet = h.resume(c, token)
    path = Path(packet["workdir"]) / "result.txt"
    path.write_text(content)
    r = h.submit_result(c, token, "result", [str(path)], {"verified": "checked result.txt"})
    h.host_finished(c, token, "native host completed", successful=True)
    return r


def error(code, fn, *args, **kwargs):
    with pytest.raises(h.HarnessError) as exc:
        fn(*args, **kwargs)
    assert exc.value.code == code


def test_parallel_fanin_verified_delivery_and_restart(engine):
    c, repo = engine
    wid = work(engine)
    tasks = h.plan_tasks(
        c, wid, [task("left"), task("right"), task("integrate", depends_on=["left", "right"])]
    )["tasks"]
    error("dependencies_pending", h.dispatch, c, tasks["integrate"], "premature")
    left, right = launch(c, tasks["left"]), launch(c, tasks["right"])
    lr, rr = submit(c, left), submit(c, right)
    error("dependencies_pending", h.dispatch, c, tasks["integrate"], "still-premature")
    h.review_result(c, lr["result_id"], True, "independently checked left")
    h.review_result(c, rr["result_id"], True, "independently checked right")
    restarted = db.connect(repo / ".board" / "graph.db")
    try:
        integration = launch(restarted, tasks["integrate"])
        packet = h.resume(restarted, integration["capability"])
        assert {i["result_id"] for i in packet["inputs"]} == {lr["result_id"], rr["result_id"]}
        ir = submit(restarted, integration)
        error(
            "work_not_ready",
            h.finish_work,
            restarted,
            wid,
            "done",
            {"delivered": [ir["result_id"]]},
        )
        h.review_result(restarted, ir["result_id"], True, "integration matches acceptance")
        assert (
            h.finish_work(restarted, wid, "done", {"delivered": [ir["result_id"]]})["state"]
            == "completed"
        )
        assert h.status(restarted, wid)["work"]["delivery"]["summary"] == "done"
    finally:
        restarted.close()


def test_plan_atomic_cycles_and_replay(engine):
    c, _ = engine
    wid = work(engine)
    error(
        "dependency_cycle",
        h.plan_tasks,
        c,
        wid,
        [task("a", depends_on=["b"]), task("b", depends_on=["a"])],
    )
    assert h.status(c, wid)["tasks"] == []
    error("missing_dependency", h.plan_tasks, c, wid, [task(depends_on=["missing"])])
    plan = [task("a"), task("b", depends_on=["a"])]
    assert h.plan_tasks(c, wid, plan) == h.plan_tasks(c, wid, plan)
    error("idempotency_conflict", h.plan_tasks, c, wid, [task("a", spec="changed")])


def test_start_and_dispatch_idempotency(engine):
    c, repo = engine
    args = (c, "start", "goal", ["ok"], {}, repo)
    a = h.start_work(*args)
    assert h.start_work(*args) == a
    error("idempotency_conflict", h.start_work, c, "start", "different", ["ok"], {}, repo)
    tid = h.plan_tasks(c, a["work_id"], [task()])["tasks"]["a"]
    dispatched = h.dispatch(c, tid, "dispatch")
    replay = h.dispatch(c, tid, "dispatch")
    assert replay["attempt_id"] == dispatched["attempt_id"]
    assert "capability" not in replay and replay["replayed"]
    assert len(h.status(c, a["work_id"])["tasks"][0]["attempts"]) == 1


def test_authorization_and_validation(engine):
    c, _ = engine
    wid = work(engine)
    error(
        "outside_authorization",
        h.plan_tasks,
        c,
        wid,
        [task(actions=["write"], scope=["elsewhere"])],
    )
    error("invalid_scope", h.plan_tasks, c, wid, [task(actions=["write"])])
    error("invalid_scope", h.plan_tasks, c, wid, [task(scope=["../secret"])])
    error("invalid_scope", h.plan_tasks, c, wid, [task(scope=[".board"])])
    error(
        "invalid_request", h.start_work, c, "bad", "goal", ["ok"], {"max_parallel": True}, engine[1]
    )
    error(
        "invalid_request", h.start_work, c, "bad", "goal", ["ok"], {"ignored": "field"}, engine[1]
    )
    assert not h.status(c, wid)["tasks"]


def test_artifacts_evidence_snapshot_and_host_completion(engine):
    c, _ = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    attempt = launch(c, tid)
    token = attempt["capability"]
    path = Path(h.resume(c, token)["workdir"]) / "result.txt"
    error(
        "artifact_missing", h.submit_result, c, token, "done", [str(path)], {"verified": "checked"}
    )
    path.write_text("version one")
    error("missing_evidence", h.submit_result, c, token, "done", [str(path)], {})
    error(
        "outside_authorization",
        h.submit_result,
        c,
        token,
        "done",
        ["/etc/passwd"],
        {"verified": "checked"},
    )
    result = h.submit_result(c, token, "done", [str(path)], {"verified": "checked"})
    assert h.submit_result(c, token, "done", [str(path)], {"verified": "checked"})["replayed"]
    error("host_still_running", h.review_result, c, result["result_id"], True, "checked")
    path.write_text("version two")
    h.host_finished(c, token, "exited", True)
    h.review_result(c, result["result_id"], True, "checked snapshot")
    stored = h.status(c, wid)["tasks"][0]["results"][0]["payload"]["artifacts"][0]
    assert Path(stored["snapshot"]).read_text() == "version one"
    Path(stored["snapshot"]).write_text("tampered")
    error("artifact_changed", h.finish_work, c, wid, "done", {"delivered": [result["result_id"]]})


def test_symlink_cannot_escape_artifact_scope(engine):
    c, repo = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task(scope=["src"], actions=["write"])])["tasks"]["a"]
    (repo / "src").symlink_to("/etc", target_is_directory=True)
    attempt = launch(c, tid)
    error(
        "outside_authorization",
        h.submit_result,
        c,
        attempt["capability"],
        "done",
        ["src/passwd"],
        {"verified": "checked"},
    )


def test_rejection_checkpoint_budget_and_stale_attempt(engine):
    c, _ = engine
    wid = work(engine, max_attempts=2)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    a = launch(c, tid)
    h.checkpoint(c, a["capability"], {"next": "check hypothesis"})
    r = submit(c, a, "confident but wrong")
    h.review_result(c, r["result_id"], False, "evidence does not substantiate claim")
    b = launch(c, tid)
    assert h.resume(c, b["capability"])["checkpoint"] == {"next": "check hypothesis"}
    error("execution_closed", h.checkpoint, c, a["capability"], {"overwrite": True})
    r2 = submit(c, b)
    h.review_result(c, r2["result_id"], False, "still wrong")
    error("budget_exhausted", h.dispatch, c, tid, "third")


def test_events_replay_until_ack_and_worker_isolation(engine):
    c, _ = engine
    wid = work(engine)
    tids = h.plan_tasks(c, wid, [task("a"), task("b")])["tasks"]
    a, b = launch(c, tids["a"]), launch(c, tids["b"])
    first = h.resume(c, a["capability"])["events"]
    assert first == h.resume(c, a["capability"])["events"]
    h.ack_events(c, wid, a["attempt_id"], first["cursor"], a["attempt_id"])
    assert h.resume(c, a["capability"])["events"]["events"] == []
    assert h.resume(c, b["capability"])["events"]["events"]
    error("unauthorized", h.resume, c, "forged-owner-name")
    error("invalid_cursor", h.ack_events, c, wid, "conductor", 99999)
    public = json.dumps(h.status(c, wid)) + json.dumps(h.read_events(c, wid))
    assert a["capability"] not in public and "token_hash" not in public


def test_cancel_keeps_resource_until_actual_stop(engine):
    c, _ = engine
    wid = work(engine)
    tids = h.plan_tasks(c, wid, [task("a", resources=["gpu:0"]), task("b", resources=["gpu:0"])])[
        "tasks"
    ]
    a = launch(c, tids["a"])
    h.request_stop(c, a["attempt_id"], "stop training")
    assert h.resume(c, a["capability"])["state"] == "cancel_requested"
    error("resource_busy", h.dispatch, c, tids["b"], "before-stop")
    error("execution_closed", h.checkpoint, c, a["capability"], {})
    h.host_finished(c, a["capability"], "confirmed process stopped")
    assert launch(c, tids["b"])["state"] == "queued"


def test_revision_invalidates_results_and_running_attempts(engine):
    c, repo = engine
    wid = work(engine)
    tids = h.plan_tasks(c, wid, [task("a"), task("b")])["tasks"]
    a, b = launch(c, tids["a"]), launch(c, tids["b"])
    ar = submit(c, a)
    h.review_result(c, ar["result_id"], True, "matches original goal")
    pol = h.status(c, wid)["work"]["policy"]
    assert (
        h.revise_work(
            c,
            wid,
            "changed goal",
            ["delivered"],
            pol,
            "user changed goal",
            1,
            {"a": {"spec": "new component spec", "acceptance": ["verified"]}},
        )["revision"]
        == 2
    )
    error(
        "revision_conflict",
        h.revise_work,
        c,
        wid,
        "changed goal",
        ["delivered"],
        pol,
        "repeated request",
        1,
    )
    error("stale_execution", h.checkpoint, c, b["capability"], {})
    error("stale_execution", h.review_result, c, ar["result_id"], True, "matches original goal")
    h.host_finished(c, b["capability"], "old execution stopped")
    new = launch(c, tids["a"])
    assert h.resume(c, new["capability"])["goal"] == "changed goal"
    assert h.resume(c, new["capability"])["current_revision"] == 2
    assert h.resume(c, new["capability"])["task"]["spec"] == "new component spec"
    old_attempt = h.status(c, wid)["tasks"][0]["attempts"][0]
    assert old_attempt["contract"]["task"]["spec"] == "produce a"


def test_decision_pauses_dispatch_without_expanding_authorization(engine):
    c, _ = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    decision = h.request_decision(c, wid, "which approach?", ["A", "B"], "A")
    error("work_paused", h.dispatch, c, tid, "paused")
    error("invalid_request", h.resolve_decision, c, decision["decision_id"], "C", "reason")
    h.resolve_decision(c, decision["decision_id"], "A", "user chose A")
    assert h.status(c, wid)["work"]["state"] == "active"
    error(
        "outside_authorization",
        h.plan_tasks,
        c,
        wid,
        [task("outside", actions=["write"], scope=["other"])],
    )


def test_concurrent_resource_reservation_has_one_winner(engine):
    c, repo = engine
    wid = work(engine)
    tids = list(
        h.plan_tasks(c, wid, [task("a", resources=["gpu"]), task("b", resources=["gpu"])])[
            "tasks"
        ].values()
    )
    barrier, results = threading.Barrier(2), []

    def run(tid):
        other = db.connect(repo / ".board" / "graph.db")
        try:
            barrier.wait()
            try:
                results.append(h.dispatch(other, tid, tid))
            except h.HarnessError as exc:
                results.append(exc.code)
        finally:
            other.close()

    threads = [threading.Thread(target=run, args=(tid,)) for tid in tids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert sum(isinstance(r, dict) for r in results) == 1
    assert "resource_busy" in results


def test_overlapping_write_scope_reservation(engine):
    c, _ = engine
    wid = work(engine)
    tids = h.plan_tasks(
        c,
        wid,
        [
            task("a", actions=["write"], scope=["src"]),
            task("b", actions=["write"], scope=["src/module.py"]),
        ],
    )["tasks"]
    launch(c, tids["a"])
    error("scope_busy", h.dispatch, c, tids["b"], "overlap")


def test_bridge_executes_and_submission_still_requires_review(engine, tmp_path):
    c, _ = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    script = tmp_path / "host.py"
    script.write_text("""import json,sys
from pathlib import Path
p=json.load(sys.stdin)
f=Path(p["workdir"])/"result.txt"
f.write_text("host output")
print(json.dumps({"summary":"done","artifacts":[str(f)],"evidence":{"verified":"checked output"}}))
""")
    a = h.dispatch(c, tid, "bridge")
    r = runner.run_attempt(h.board_dir(c), a["capability"], [sys.executable, str(script)])
    assert r["state"] == "submitted"
    assert h.status(c, wid)["tasks"][0]["state"] == "submitted"
    error(
        "execution_closed",
        runner.run_attempt,
        h.board_dir(c),
        a["capability"],
        [sys.executable, str(script)],
    )


def test_bridge_failure_and_timeout(engine, tmp_path):
    c, _ = engine
    wid = work(engine, timeout_seconds=1)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    a = h.dispatch(c, tid, "bad-json")
    result = runner.run_attempt(
        h.board_dir(c), a["capability"], [sys.executable, "-c", "print('not JSON')"]
    )
    assert result["state"] == "failed"
    b = h.dispatch(c, tid, "timeout")
    result = runner.run_attempt(
        h.board_dir(c), b["capability"], [sys.executable, "-c", "import time; time.sleep(30)"]
    )
    assert result["state"] == "failed"
    assert h.status(c, wid)["tasks"][0]["attempts"][-1]["host_stopped"] == 1


def test_bridge_cancellation_stops_process_before_releasing_resource(engine):
    c, repo = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task(resources=["gpu"])])["tasks"]["a"]
    attempt = h.dispatch(c, tid, "cancel-bridge")
    results = []
    thread = threading.Thread(
        target=lambda: results.append(
            runner.run_attempt(
                repo / ".board",
                attempt["capability"],
                [sys.executable, "-c", "import time; time.sleep(30)"],
            )
        )
    )
    thread.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if h.status(c, wid)["tasks"][0]["attempts"][0]["state"] == "running":
            break
        time.sleep(0.02)
    h.request_stop(c, attempt["attempt_id"], "user canceled")
    thread.join(timeout=6)
    assert not thread.is_alive()
    assert results[0]["state"] == "canceled"
    assert h.status(c, wid)["tasks"][0]["attempts"][0]["host_stopped"] == 1


def test_detached_bridge_launch_and_dispatch_replay(engine, monkeypatch):
    c, _ = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    host = Path(__file__).resolve().parents[1] / "examples" / "component_host.py"
    # The sample host rejects name 'a': verify asynchronous failure persists.
    monkeypatch.setenv("GB_RUNNER_COMMAND", json.dumps([sys.executable, str(host)]))
    a = runner.launch(c, tid, "async")
    b = runner.launch(c, tid, "async")
    assert a["attempt_id"] == b["attempt_id"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        snapshot = h.status(c, wid)
        if snapshot["tasks"][0]["attempts"][0]["state"] == "failed":
            break
        time.sleep(0.05)
    assert snapshot["tasks"][0]["attempts"][0]["state"] == "failed"
    assert len(snapshot["tasks"][0]["attempts"]) == 1


def test_failed_host_invalidates_early_worker_submission(engine):
    c, _ = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    a = launch(c, tid)
    path = Path(h.resume(c, a["capability"])["workdir"]) / "result.txt"
    path.write_text("premature result")
    r = h.submit_result(
        c, a["capability"], "done", [str(path)], {"verified": "claimed verification"}
    )
    h.host_finished(c, a["capability"], "host crashed after submitting")
    error(
        "result_not_ready",
        h.review_result,
        c,
        r["result_id"],
        True,
        "cannot accept crashed execution",
    )
    assert h.status(c, wid)["tasks"][0]["state"] == "pending"


def test_unavailable_bridge_does_not_reserve_capacity(engine, monkeypatch):
    c, _ = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    monkeypatch.delenv("GB_RUNNER_COMMAND", raising=False)
    error("host_unavailable", runner.launch, c, tid, "missing")
    assert h.status(c, wid)["tasks"][0]["attempts"] == []


def test_cli_json_and_harness_scaffold(tmp_path, capsys):
    repo = tmp_path / "project"
    assert cli.main(["init", str(repo), "--mode", "harness", "--host", "omp"]) == 0
    capsys.readouterr()
    cfg = json.loads((repo / ".mcp.json").read_text())
    assert cfg["mcpServers"]["graphboard"]["env"]["GB_HARNESS_ROLE"] == "conductor"
    assert "Submission is not acceptance" in (repo / ".omp/agents/gb.md").read_text()
    assert "gbh_resume" in (repo / "AGENTS.md").read_text()
    request = tmp_path / "request.json"
    request.write_text(
        json.dumps({"request_id": "cli", "goal": "goal", "acceptance": ["ok"], "authorization": {}})
    )
    assert (
        cli.main(["--board", str(repo / ".board"), "harness", "start", "--input", str(request)])
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and result["work_id"]


def test_worker_mcp_surface_and_errors(engine, monkeypatch):
    from mcp.server.mcpserver import MCPServer

    c, repo = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    attempt = launch(c, tid)
    monkeypatch.setenv("GB_ATTEMPT_CAPABILITY", attempt["capability"])
    srv = MCPServer("worker-test")
    infra = SimpleNamespace(
        conn=lambda: db.connect(repo / ".board" / "graph.db"), repo=lambda: repo
    )
    tools_harness.register(srv, infra, "worker")
    names = {t.name for t in asyncio.run(srv.list_tools())}
    assert names == {"gbh_resume", "gbh_checkpoint", "gbh_submit", "gbh_ack"}
    result = asyncio.run(srv.call_tool("gbh_resume", {}))
    packet = json.loads(result.content[0].text)
    assert packet["ok"] and packet["task_id"] == tid
    h.request_stop(c, attempt["attempt_id"], "cancel")
    result = asyncio.run(srv.call_tool("gbh_checkpoint", {"value": {"position": "late"}}))
    err = json.loads(result.content[0].text)
    assert not err["ok"] and err["code"] == "execution_closed"


def test_conductor_mcp_structured_roundtrip(engine):
    from mcp.server.mcpserver import MCPServer

    c, repo = engine
    srv = MCPServer("conductor-test")
    infra = SimpleNamespace(
        conn=lambda: db.connect(repo / ".board" / "graph.db"), repo=lambda: repo
    )
    tools_harness.register(srv, infra, "conductor")

    def call(name, args):
        result = asyncio.run(srv.call_tool(name, args))
        assert not result.is_error
        return json.loads(result.content[0].text)

    created = call(
        "gba_harness_start",
        {"request_id": "mcp", "goal": "goal", "acceptance": ["ok"], "policy": {}},
    )
    wid = created["work_id"]
    assert created["ok"]
    plan = call("gba_harness_plan", {"work_id": wid, "tasks": [task()]})
    dispatched = call(
        "gba_harness_dispatch",
        {"task_id": plan["tasks"]["a"], "request_id": "mcp-dispatch", "native": True},
    )
    assert dispatched["packet"]["task"]["spec"] == "produce a"
    assert dispatched["worker_mcp"]["environment"]["GB_HARNESS_ROLE"] == "worker"
    assert (
        dispatched["worker_mcp"]["environment"]["GB_ATTEMPT_CAPABILITY"] == dispatched["capability"]
    )
    started = call(
        "gba_harness_started", {"capability": dispatched["capability"], "host_ref": "native:1"}
    )
    assert started["state"] == "running"
    events = call("gba_harness_events", {"work_id": wid})
    call("gba_harness_ack", {"work_id": wid, "cursor": events["cursor"]})
    assert call("gba_harness_events", {"work_id": wid})["events"] == []
    public = call("gba_harness_status", {"work_id": wid})
    assert dispatched["capability"] not in json.dumps(public)
    err = call(
        "gba_harness_review", {"result_id": "missing", "accepted": True, "rationale": "review"}
    )
    assert not err["ok"] and err["code"] == "not_found"


def test_real_worker_server_excludes_all_governance(engine):
    c, repo = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    attempt = launch(c, tid)
    env = os.environ.copy()
    env.update(
        GB_HARNESS_ROLE="worker",
        GB_ATTEMPT_CAPABILITY=attempt["capability"],
        GB_BOARD=str(repo / ".board"),
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import asyncio,json; from graphboard.server import server; "
            "print(json.dumps([t.name for t in asyncio.run(server.list_tools())]))",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert set(json.loads(result.stdout)) == {
        "gbh_resume",
        "gbh_checkpoint",
        "gbh_submit",
        "gbh_ack",
    }


def test_cancel_during_artifact_staging_prevents_commit(engine, monkeypatch):
    c, repo = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    attempt = launch(c, tid)
    token = attempt["capability"]
    path = Path(h.resume(c, token)["workdir"]) / "result.txt"
    path.write_text("output being staged")
    original = h.stage_artifacts

    @contextlib.contextmanager
    def stage_and_cancel(*args, **kwargs):
        with original(*args, **kwargs) as staged:
            # Another connection can cancel while files are being staged.
            other = db.connect(repo / ".board" / "graph.db")
            try:
                h.request_stop(other, attempt["attempt_id"], "cancel during copy")
            finally:
                other.close()
            yield staged

    monkeypatch.setattr(h, "stage_artifacts", stage_and_cancel)
    error(
        "execution_closed", h.submit_result, c, token, "done", [str(path)], {"verified": "checked"}
    )
    assert h.status(c, wid)["tasks"][0]["results"] == []
    assert not list((path.parent.parent / "artifacts").glob(".staging-*"))


def test_revision_during_git_preparation_prevents_dispatch(engine, monkeypatch):
    c, repo = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    pol = h.status(c, wid)["work"]["policy"]

    def revise_while_reading_git(_repo):
        other = db.connect(repo / ".board" / "graph.db")
        try:
            h.revise_work(other, wid, "new goal", ["delivered"], pol, "user changed goal", 1)
        finally:
            other.close()
        return None

    monkeypatch.setattr(h, "git_baseline", revise_while_reading_git)
    error("revision_conflict", h.dispatch, c, tid, "stale-preparation")
    assert h.status(c, wid)["tasks"][0]["attempts"] == []


def test_atomic_host_configuration_keeps_old_file_on_failure(engine, monkeypatch):
    c, _ = engine
    board = h.board_dir(c)
    path = host_config.save_command(board, ["old-host"])
    assert path.stat().st_mode & 0o777 == 0o600

    def failed_replace(_self, _target):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(Path, "replace", failed_replace)
    with pytest.raises(OSError, match="simulated disk failure"):
        host_config.save_command(board, ["new-host"])
    assert json.loads(path.read_text()) == ["old-host"]
    assert not [p for p in board.iterdir() if p.name.startswith("tmp")]
    error("invalid_host", host_config.validate_argv, ["host\0invalid"])


def test_unknown_schema_version_closes_connection_without_rewriting_work(engine, monkeypatch):
    c, repo = engine
    wid = work(engine)
    c.execute("UPDATE meta SET value='999' WHERE key='harness_schema_version'")
    c.commit()
    created = []
    original = sqlite3.connect

    class TrackingConnection(sqlite3.Connection):
        closed = False

        def close(self):
            self.closed = True
            super().close()

    def connect(*args, **kwargs):
        conn = original(*args, factory=TrackingConnection, **kwargs)
        created.append(conn)
        return conn

    monkeypatch.setattr(db.sqlite3, "connect", connect)
    with pytest.raises(sqlite3.DatabaseError, match="unsupported harness schema"):
        db.connect(repo / ".board" / "graph.db")
    assert created[0].closed
    assert h.status(c, wid)["work"]["goal"] == "implement and verify"


def test_supervisor_sigterm_stops_host_and_records_failure(engine, monkeypatch):
    c, _ = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task()])["tasks"]["a"]
    monkeypatch.setenv(
        "GB_RUNNER_COMMAND", json.dumps([sys.executable, "-c", "import time; time.sleep(30)"])
    )
    runner.launch(c, tid, "signal-supervisor")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        attempt = h.status(c, wid)["tasks"][0]["attempts"][0]
        if attempt["state"] == "running":
            break
        time.sleep(0.02)
    assert attempt["state"] == "running"
    os.kill(int(attempt["host_ref"].split(":")[1]), signal.SIGTERM)
    while time.monotonic() < deadline:
        attempt = h.status(c, wid)["tasks"][0]["attempts"][0]
        if attempt["state"] == "failed":
            break
        time.sleep(0.02)
    assert attempt["state"] == "failed"
    assert attempt["host_stopped"] == 1


def test_programming_error_retains_traceback_and_closes_attempt(engine, monkeypatch):
    c, repo = engine
    wid = work(engine)
    tid = h.plan_tasks(c, wid, [task("left")])["tasks"]["left"]
    attempt = h.dispatch(c, tid, "programming-error")
    host = Path(__file__).resolve().parents[1] / "examples" / "component_host.py"

    def broken_submission(*args, **kwargs):
        raise TypeError("simulated programming defect")

    monkeypatch.setattr(h, "submit_result", broken_submission)
    with pytest.raises(TypeError, match="simulated programming defect"):
        runner.run_attempt(repo / ".board", attempt["capability"], [sys.executable, str(host)])
    stored = h.status(c, wid)["tasks"][0]["attempts"][0]
    assert stored["state"] == "failed" and stored["host_stopped"] == 1
