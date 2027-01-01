# graphboard 0.5 — Blood edition (first cut)

graphboard is a durable delegated-work harness for small agents: work is
planned as a task graph on a board, workers claim attempts with a capability
token, checkpoint as they go, submit results with evidence, and a reviewer
accepts or sends the task back for rework. State lives outside any single
agent's context window, so long-horizon work survives restarts and short
context models can do real work through a thin resume pack.

This directory is the **0.5 rewrite in [Blood](https://blood-lang.org)**
(pinned: 0.0.30), built by graphboard's own method — tasks on a board,
workers dispatched, evidence reviewed. The Python implementation at the
repo root (v0.3) remains the reference; this package ports its harness core
and drops the legacy graph system, MCP layer, and decision subsystem for
the first cut.

## Run

```sh
export PATH="$HOME/.blood/bin:$PATH"   # blood 0.0.30
cd blood
blood test
blood run -- demo                      # fake-host closed loop
blood build -o /tmp/graphboard         # native binary
```

## CLI

Board path: `--board PATH` > `$GRAPHBOARD_BOARD` > `.graphboard/board.json`.

```sh
graphboard init
graphboard start <request_id> <goal> --accept a,b [--parallel N] [--attempts N]
graphboard plan <work_id> <name> <spec> --accept a,b [--depends x,y]
graphboard dispatch <request_id> <task_id>     # prints attempt + capability (once)
graphboard started <capability>
graphboard checkpoint <capability> <text>
graphboard submit <capability> <summary> --evidence k=text ...
graphboard stopped <attempt_id> [ok|fail]      # trusted host channel
graphboard review <result_id> accept|reject <rationale>
graphboard resume <capability>                 # thin execution pack
graphboard status
graphboard finish <work_id> --evidence k=result_id ...
graphboard cancel <work_id>
graphboard demo
```

## Semantics kept from v0.3

- Five-object model: work / task / attempt / result / event.
- `host_stopped` is separate from attempt state: a submitted result cannot
  be reviewed until the host confirms the worker actually stopped.
- Dispatch gates: work active, task pending, dependencies accepted,
  attempt budget, parallel capacity.
- Submit evidence keys must exactly cover the task acceptance criteria.
- Reject sends the task back to pending; the next attempt inherits the
  checkpoint. Submission is not acceptance.
- Idempotency: `start`/`dispatch` take a `request_id`; replay returns the
  original record and never re-issues the capability. Same id with
  different content is an `idempotency_conflict`.
- Capability tokens are shown once; only a SipHash of the token is stored.
- `resume` returns contract snapshot + accepted inputs + checkpoint —
  no project history dump.
- `finish` requires every task accepted and evidence exactly covering the
  work acceptance, referencing accepted results.

## Tradeoffs in this first cut

- **Persistence is one JSON document** (`@derive(std.Json)` +
  `Fs.write_atomic`) instead of SQLite. `sql.sqlite` exists in the Blood
  package catalog, but it pulls capability grants (Clock/Fs/Random/Stdio
  via `bsqlite`) and a query API that would have dominated the first cut;
  the state machine is storage-agnostic and the swap is a later step.
  Consequence: single-writer assumption — no cross-process locking yet
  (v0.3 used SQLite WAL + `BEGIN IMMEDIATE`).
- No MCP server, no decision subsystem, no revise/cancel-request
  machinery beyond `cancel`, no artifact snapshotting (evidence is text),
  no scope/resource exclusivity gates, no process supervision — `stopped`
  is the trusted-host seam a real runner will call.
- Blood is pre-alpha with no backward compatibility before 1.0; the
  toolchain is pinned to 0.0.30 and upgrades go through `blood rewrite`.
