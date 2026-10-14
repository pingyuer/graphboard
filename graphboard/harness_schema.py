"""Additive schema for delegated work; legacy graph tables remain untouched."""

from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 1
VERSION_KEY = "harness_schema_version"

SCHEMA = """
CREATE TABLE IF NOT EXISTS h_works(
 id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE, request_hash TEXT NOT NULL,
 goal TEXT NOT NULL, acceptance TEXT NOT NULL, policy TEXT NOT NULL, repo TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1,
 state TEXT NOT NULL CHECK(state IN ('active','awaiting_decision','completed','canceled')),
 delivery TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS h_tasks(
 id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES h_works(id), name TEXT NOT NULL,
 spec TEXT NOT NULL, acceptance TEXT NOT NULL, actions TEXT NOT NULL,
 scope TEXT NOT NULL, resources TEXT NOT NULL, state TEXT NOT NULL
 CHECK(state IN ('pending','executing','submitted','accepted')),
 UNIQUE(work_id,name)
);
CREATE TABLE IF NOT EXISTS h_dependencies(
 task_id TEXT NOT NULL REFERENCES h_tasks(id), dependency_id TEXT NOT NULL REFERENCES h_tasks(id),
 PRIMARY KEY(task_id,dependency_id), CHECK(task_id != dependency_id)
);
CREATE TABLE IF NOT EXISTS h_attempts(
 id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES h_tasks(id),
 request_id TEXT NOT NULL UNIQUE, revision INTEGER NOT NULL, token_hash TEXT NOT NULL UNIQUE,
 state TEXT NOT NULL CHECK(state IN
 ('queued','running','submitted','accepted','rejected','failed','cancel_requested','canceled')),
 host_ref TEXT, host_stopped INTEGER NOT NULL DEFAULT 0, checkpoint TEXT NOT NULL DEFAULT '{}',
 baseline TEXT NOT NULL, contract TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS h_one_live_attempt ON h_attempts(task_id)
 WHERE host_stopped=0 AND state IN ('queued','running','submitted','cancel_requested');
CREATE TABLE IF NOT EXISTS h_results(
 id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL UNIQUE REFERENCES h_attempts(id),
 payload TEXT NOT NULL, review TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS h_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT, work_id TEXT NOT NULL REFERENCES h_works(id),
 attempt_id TEXT REFERENCES h_attempts(id), kind TEXT NOT NULL,
 payload TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS h_cursors(
 work_id TEXT NOT NULL REFERENCES h_works(id), consumer TEXT NOT NULL,
 cursor INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(work_id,consumer)
);
CREATE TABLE IF NOT EXISTS h_decisions(
 id TEXT PRIMARY KEY, work_id TEXT NOT NULL REFERENCES h_works(id),
 question TEXT NOT NULL, options TEXT NOT NULL, recommendation TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('open','resolved')), resolution TEXT
);
"""


def initialize(conn: sqlite3.Connection) -> None:
    """Initialize atomically, or reject unknown versions without rewriting data."""
    row = conn.execute("SELECT value FROM meta WHERE key=?", (VERSION_KEY,)).fetchone()
    if row is not None:
        if row["value"] != str(SCHEMA_VERSION):
            raise sqlite3.DatabaseError(f"unsupported harness schema version: {row['value']}")
        return
    columns = {item["name"] for item in conn.execute("PRAGMA table_info(h_attempts)")}
    if columns and not {"host_stopped", "baseline", "checkpoint", "contract"} <= columns:
        raise sqlite3.DatabaseError(
            "unversioned harness schema is incompatible; explicit migration required"
        )
    try:
        conn.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key,value) VALUES(?,?)", (VERSION_KEY, str(SCHEMA_VERSION))
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
