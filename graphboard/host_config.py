"""Validated, atomic configuration for a trusted process host."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .harness_support import encode, fail


def validate_argv(value: object) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(item, str) or not item or "\0" in item for item in value)
    ):
        fail("invalid_host", "host argv must be a nonempty list of strings without NUL characters")
    return list(value)


def load_command(board: Path | None = None) -> list[str]:
    raw = os.environ.get("GB_RUNNER_COMMAND", "")
    if not raw and board is not None:
        path = board / "harness-host.json"
        if path.exists():
            raw = path.read_text(encoding="utf-8")
    if not raw:
        fail("host_unavailable", "configure a trusted host bridge argv or set GB_RUNNER_COMMAND")
    try:
        return validate_argv(json.loads(raw))
    except json.JSONDecodeError as exc:
        fail("invalid_host", f"host command is not valid JSON: {exc.msg}")


def save_command(board: Path, value: object) -> Path:
    argv = validate_argv(value)
    destination = board / "harness-host.json"
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=board, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(encode(argv))
            stream.flush()
            os.fsync(stream.fileno())
        # NamedTemporaryFile uses mode 0600. Readers see either the old complete
        # command or the new complete command, never a partially written JSON file.
        temporary.replace(destination)
        descriptor = os.open(board, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return destination
