"""Run two components in parallel, review them, integrate and deliver.

Usage: python examples/harness_demo.py [--directory /tmp/graphboard-demo]
"""

import argparse
import sys
import tempfile
import time
from pathlib import Path

# Allow execution from a source checkout without an editable installation.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from graphboard import db, runner
from graphboard import harness as h


def demonstrate(directory):
    repo = Path(directory).resolve()
    repo.mkdir(parents=True, exist_ok=True)
    if (repo / ".board" / "graph.db").exists():
        raise ValueError("use a fresh demo directory")
    c = db.connect(repo / ".board" / "graph.db")
    try:
        host = Path(__file__).with_name("component_host.py").resolve()
        (repo / ".board" / "harness-host.json").write_text(h.encode([sys.executable, str(host)]))
        wid = h.start_work(
            c,
            "demo",
            "produce 1 and 2, independently verify and sum them",
            ["sum equals 3"],
            {"max_parallel": 2, "timeout_seconds": 10},
            repo,
        )["work_id"]
        h.plan_tasks(
            c,
            wid,
            [
                {
                    "name": "left",
                    "spec": "Produce an artifact containing integer 1.",
                    "acceptance": ["value equals 1"],
                },
                {
                    "name": "right",
                    "spec": "Produce an artifact containing integer 2.",
                    "acceptance": ["value equals 2"],
                },
                {
                    "name": "integrate",
                    "spec": "Sum integers from the two accepted input snapshots.",
                    "acceptance": ["value equals 3"],
                    "depends_on": ["left", "right"],
                },
            ],
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            runner.tick(c, wid)
            snapshot = h.status(c, wid)
            for task in snapshot["tasks"]:
                if task["state"] != "submitted":
                    continue
                result = task["results"][-1]
                artifact = result["payload"]["artifacts"][0]
                expected = {"left": 1, "right": 2, "integrate": 3}[task["name"]]
                # Validate bytes independently; never trust the worker's summary.
                actual = int(Path(artifact["snapshot"]).read_text())
                h.review_result(
                    c,
                    result["id"],
                    actual == expected,
                    f"Read snapshot: expected {expected}, observed {actual}",
                )
            snapshot = h.status(c, wid)
            if all(t["state"] == "accepted" for t in snapshot["tasks"]):
                integration = next(t for t in snapshot["tasks"] if t["name"] == "integrate")
                rid = integration["results"][-1]["id"]
                h.finish_work(
                    c,
                    wid,
                    "Independent components verified; integrated sum is 3",
                    {"sum equals 3": [rid]},
                )
                print(
                    h.encode(
                        {
                            "work_id": wid,
                            "board": str(repo / ".board"),
                            "delivery": h.status(c, wid)["work"]["delivery"],
                        }
                    )
                )
                return
            time.sleep(0.1)
        raise TimeoutError("demo did not complete; inspect harness status and bridge logs")
    finally:
        c.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory")
    args = parser.parse_args()
    if args.directory:
        demonstrate(args.directory)
    else:
        with tempfile.TemporaryDirectory(prefix="graphboard-demo-") as directory:
            demonstrate(directory)


if __name__ == "__main__":
    main()
