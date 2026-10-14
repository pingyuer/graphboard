"""Stage large artifacts without holding a SQLite write transaction."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .harness_support import fail, file_digest
from .harness_types import JsonObject

CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class StagedArtifact:
    source: str
    temporary: Path
    snapshot: Path
    sha256: str
    size: int

    def publish(self) -> JsonObject:
        """Publish a complete blob without overwriting a previously stored snapshot."""
        try:
            os.link(self.temporary, self.snapshot)
        except FileExistsError:
            if file_digest(self.snapshot) != self.sha256:
                fail("artifact_changed", "existing artifact snapshot has changed")
        return {
            "source": self.source,
            "snapshot": str(self.snapshot),
            "sha256": self.sha256,
            "bytes": self.size,
        }


def authorized_artifact(path: Path, repo: Path, output: Path, scope: Sequence[str]) -> bool:
    if output.resolve().is_relative_to(output.parent.resolve()) and path.is_relative_to(
        output.resolve()
    ):
        return True
    return any(
        path.is_relative_to((repo / item).resolve())
        and (repo / item).resolve().is_relative_to(repo)
        for item in scope
    )


@contextmanager
def stage_artifacts(
    sources: Sequence[str], repo: Path, attempt_directory: Path, scope: Sequence[str]
) -> Iterator[list[StagedArtifact]]:
    snapshots = attempt_directory / "artifacts"
    snapshots.mkdir(parents=True, exist_ok=True)
    output = attempt_directory / "out"
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=snapshots) as staging:
        artifacts = []
        for index, source in enumerate(sources):
            path = Path(source)
            path = (repo / path).resolve() if not path.is_absolute() else path.resolve()
            if not authorized_artifact(path, repo, output, scope):
                fail("outside_authorization", f"artifact outside task scope: {source}")
            if not path.is_file():
                fail("artifact_missing", f"artifact does not exist: {source}")
            temporary = Path(staging) / str(index)
            sha, size = hashlib.sha256(), 0
            with path.open("rb") as src, temporary.open("xb") as dst:
                for chunk in iter(lambda: src.read(CHUNK_SIZE), b""):
                    sha.update(chunk)
                    size += len(chunk)
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
            hexdigest = sha.hexdigest()
            artifacts.append(
                StagedArtifact(source, temporary, snapshots / hexdigest, hexdigest, size)
            )
        yield artifacts


def publish_artifacts(artifacts: Sequence[StagedArtifact]) -> list[JsonObject]:
    manifest = [artifact.publish() for artifact in artifacts]
    # File contents were fsynced while staging. Persist their directory entries
    # before committing references in SQLite. Failed commits may leave unreferenced blobs.
    if artifacts:
        descriptor = os.open(artifacts[0].snapshot.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return manifest


def verify_artifacts(payload: JsonObject) -> None:
    for artifact in payload["artifacts"]:
        path = Path(artifact["snapshot"])
        try:
            valid = path.is_file() and file_digest(path) == artifact["sha256"]
        except OSError:
            valid = False
        if not valid:
            fail("artifact_changed", "stored artifact missing, unreadable or changed")
