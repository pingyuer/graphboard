# graphboard

[简体中文](README.zh-CN.md)

**A durable delegated-work harness for small agents.**

graphboard looks dumb. That is the point. It was built when long context was
expensive and agent memory was a mess, so state was pushed out of the model
and onto a board: tasks, dependencies, authority, evidence, acceptance
criteria. A worker gets a thin slice of context, does its piece, writes back
results with evidence, and a reviewer accepts or sends it back for rework.
The work outlives any single agent's context window.

Long context got cheaper since then. The board did not become obsolete; its
value moved. It now guards against context pollution, stale memory, and
agents overstepping their authority — and it still lets short-context models
run long-horizon work without losing state.

## Two editions

- **v0.5 — Blood edition** ([`blood/`](blood/README.md)): the current
  rewrite in [Blood](https://blood-lang.org) 0.0.30, built by graphboard's
  own method — tasks on a board, workers dispatched, evidence reviewed
  before acceptance. The board constructing itself.
- **v0.3 — Python edition** (repo root): the reference implementation, with
  the full harness (SQLite, MCP conductor/worker surfaces, host bridges) and
  the legacy graph workflow. See the
  [Chinese README](README.zh-CN.md) for its detailed documentation.

## The core idea

```text
user delegates -> conductor plans -> board (persistent state)
                                        | dispatch + capability token
                                   worker agents / processes
                                        | checkpoint, submit + evidence
                                   review -> accept / rework -> integrate
```

The engine never calls a model and never hard-codes judgment into the
workflow. The conductor decides how to decompose and review; the engine
enforces what can be checked mechanically.

Invariants the board enforces:

- **Submission is not acceptance.** A result is reviewed before it counts,
  and downstream tasks only unlock on accepted dependencies.
- **Evidence must exactly cover acceptance criteria** — no more, no less.
- **No review until the host confirms stop.** `host_stopped` is tracked
  separately from attempt state; a submitted-but-still-running attempt
  holds its resources.
- **Rejection is rework, not failure.** The task returns to pending and the
  next attempt inherits the checkpoint.
- **Capability tokens are returned once** and stored only as hashes. Workers
  get four tools — `resume`, `checkpoint`, `submit`, `ack` — and no way to
  address other tasks.
- **Resume is a thin pack**: contract snapshot, accepted inputs, checkpoint.
  No director chat history, no project dump. That is what makes small
  agents viable.
- **Idempotent delegation.** `request_id` replays return the original work,
  plan, or dispatch instead of duplicating side effects.

## Quick start

### Blood edition (v0.5)

```sh
export PATH="$HOME/.blood/bin:$PATH"   # blood 0.0.30
cd blood
blood test          # 6/6: fan-in, gates, rework, idempotency, restart-resume
blood run -- demo   # parallel tasks -> fan-in -> review -> finish
```

See [`blood/README.md`](blood/README.md) for the CLI and first-cut
trade-offs (JSON persistence, single writer; SQLite is next).

### Python edition (v0.3)

```bash
pip install -e '.[test]'
gb init /path/to/new-project --mode harness --host omp   # or --host opencode
python examples/harness_demo.py --directory /tmp/graphboard-v03-demo
```

The demo starts two independent processes, verifies their output, then runs
the fan-in component and accepts the delivery.

## Status

Early, honest, and used by its author. The Blood edition is a first cut:
the harness core and its invariants are in, the MCP server, decision
subsystem, artifact snapshot hashing, and real runner supervision are next.
Blood itself is pre-alpha; the package pins 0.0.30.

## License

Apache-2.0. See [LICENSE](LICENSE).
