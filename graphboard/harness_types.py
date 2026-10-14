"""Typed contracts at harness boundaries; JSON transport stays explicit."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TypedDict

JsonObject = dict[str, Any]


class Policy(TypedDict):
    allowed_paths: list[str]
    actions: list[str]
    max_parallel: int
    max_attempts: int
    timeout_seconds: int


@dataclass(frozen=True)
class TaskDefinition:
    task_id: str
    name: str
    spec: str
    acceptance: tuple[str, ...]
    actions: tuple[str, ...]
    scope: tuple[str, ...]
    resources: tuple[str, ...]
    depends_on: tuple[str, ...]


@dataclass(frozen=True)
class HostResult:
    summary: str
    artifacts: tuple[str, ...]
    evidence: dict[str, str]
    limitations: tuple[str, ...] = ()

    @classmethod
    def parse(cls, payload: object) -> HostResult:
        from .harness_support import fail, strings, text

        if not isinstance(payload, dict) or set(payload) - {
            "summary",
            "artifacts",
            "evidence",
            "limitations",
        }:
            fail("invalid_result", "host must return a result object with known fields")
        summary = text(payload.get("summary"), "summary")
        artifacts = strings(payload.get("artifacts"), "artifacts")
        limitations = strings(payload.get("limitations", []), "limitations", nonempty=False)
        evidence = payload.get("evidence")
        if (
            not isinstance(evidence, dict)
            or not evidence
            or any(
                not isinstance(key, str)
                or not key.strip()
                or not isinstance(value, str)
                or not value.strip()
                for key, value in evidence.items()
            )
        ):
            fail("invalid_result", "evidence must map criteria to nonempty descriptions")
        return cls(summary, tuple(artifacts), dict(evidence), tuple(limitations))

    def as_request(self) -> JsonObject:
        return {
            "summary": self.summary,
            "artifacts": list(self.artifacts),
            "evidence": dict(self.evidence),
            "limitations": list(self.limitations),
        }
