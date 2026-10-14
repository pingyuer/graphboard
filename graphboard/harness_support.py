"""Shared validation, serialization and SQLite transaction primitives."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, NoReturn, cast

from .core import GbError, now_iso
from .harness_types import JsonObject, Policy

TableName = Literal["h_works", "h_tasks", "h_attempts", "h_results", "h_decisions"]
TABLES = frozenset({"h_works", "h_tasks", "h_attempts", "h_results", "h_decisions"})


class HarnessError(GbError):
    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(message)
        self.code, self.retryable = code, retryable


def fail(code: str, message: str, retryable: bool = False) -> NoReturn:
    raise HarnessError(code, message, retryable)


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def identifier(prefix: str) -> str:
    return prefix + "-" + secrets.token_hex(12)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def file_digest(path: str | Path) -> str:
    sha = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(chunk)
    return sha.hexdigest()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        fail("transaction_open", "harness requires a clean connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def get(conn: sqlite3.Connection, table: TableName, record_id: str) -> JsonObject:
    if table not in TABLES:
        raise ValueError(f"unknown harness table: {table}")
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (record_id,)).fetchone()
    if row is None:
        fail("not_found", f"unknown {table}: {record_id}")
    return dict(row)


def event(
    conn: sqlite3.Connection,
    work_id: str,
    kind: str,
    payload: JsonObject,
    attempt_id: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO h_events(work_id,attempt_id,kind,payload,created_at) VALUES(?,?,?,?,?)",
        (work_id, attempt_id, kind, encode(payload), now_iso()),
    )


def strings(value: object, field: str, nonempty: bool = True) -> list[str]:
    if (
        not isinstance(value, list)
        or (nonempty and not value)
        or any(not isinstance(x, str) or not x.strip() for x in value)
    ):
        fail("invalid_request", f"{field} must be a list of nonempty strings")
    if len(set(value)) != len(value):
        fail("invalid_request", f"{field} contains duplicates")
    return cast(list[str], value)


def text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        fail("invalid_request", f"{field} must be nonempty text")
    return value


def positive(value: object, field: str) -> int:
    if type(value) is not int or value < 1:
        fail("invalid_request", f"{field} must be a positive integer")
    return value


def paths(value: object) -> list[str]:
    items = strings(value, "paths", nonempty=False)
    for item in items:
        p = Path(item)
        if (
            p.is_absolute()
            or ".." in p.parts
            or not p.parts
            or p.parts[0]
            in (".board", ".git", ".omp", ".opencode", ".mcp.json", "opencode.json", "AGENTS.md")
        ):
            fail(
                "invalid_scope",
                "scope must contain relative project paths, excluding control files",
            )
    return [Path(p).as_posix() for p in items]


def contains(parent: str, child: str) -> bool:
    return child == parent or child.startswith(parent.rstrip("/") + "/")


def policy(value: object) -> Policy:
    if not isinstance(value, dict):
        fail("invalid_request", "policy must be an object")
    unknown = set(value) - {
        "allowed_paths",
        "actions",
        "max_parallel",
        "max_attempts",
        "timeout_seconds",
    }
    if unknown:
        fail("invalid_request", f"unknown policy fields: {sorted(unknown)}")
    actions = strings(value.get("actions", ["read"]), "actions")
    if set(actions) - {"read", "write", "test"}:
        fail("invalid_request", "actions must be read, write or test")
    return {
        "allowed_paths": paths(value.get("allowed_paths", [])),
        "actions": actions,
        "max_parallel": positive(value.get("max_parallel", 2), "max_parallel"),
        "max_attempts": positive(value.get("max_attempts", 3), "max_attempts"),
        "timeout_seconds": positive(value.get("timeout_seconds", 1800), "timeout_seconds"),
    }


def board_dir(conn: sqlite3.Connection) -> Path:
    for row in conn.execute("PRAGMA database_list"):
        if row["name"] == "main" and row["file"]:
            return Path(row["file"]).resolve().parent
    fail("configuration_error", "harness requires a file-backed main database")


def attempt_dir(conn: sqlite3.Connection, attempt_id: str) -> Path:
    return board_dir(conn) / "harness" / "attempts" / attempt_id
