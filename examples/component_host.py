"""Deterministic demonstration host for the JSON bridge; not an LLM adapter."""

import json
import sys
from pathlib import Path


def main():
    packet = json.load(sys.stdin)
    name = packet["task"]["name"]
    if name == "left":
        value = 1
    elif name == "right":
        value = 2
    elif name == "integrate":
        value = sum(
            int(Path(result["artifacts"][0]["snapshot"]).read_text()) for result in packet["inputs"]
        )
    else:
        raise ValueError("unknown demo component")
    output = Path(packet["workdir"]) / "value.txt"
    output.write_text(str(value), encoding="utf-8")
    print(
        json.dumps(
            {
                "summary": f"{name}: {value}",
                "artifacts": [str(output)],
                "evidence": {packet["task"]["acceptance"][0]: f"value.txt contains {value}"},
                "limitations": ["Deterministic demo, not model-driven execution"],
            }
        )
    )


if __name__ == "__main__":
    main()
