"""Atomic local writes for checkpoints and generated inputs."""

from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Iterator
import zlib


@contextmanager
def atomic_directory(destination: Path) -> Iterator[Path]:
    """Publish a set of files together at a new destination."""
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{destination.name}.", dir=destination.parent) as staging:
        temporary = Path(staging)
        yield temporary
        sync_directory(temporary)
        if destination.exists():
            raise FileExistsError(destination)
        temporary.rename(destination)
        sync_directory(destination.parent)


def sync_directory(directory: Path) -> None:
    """Persist directory entries after publishing a checkpoint."""
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@contextmanager
def atomic_destination(destination: Path, *, durable: bool = False) -> Iterator[Path]:
    """Write beside the destination, then atomically replace it on success."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        yield temporary
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        if durable:
            sync_directory(destination.parent)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path: Path, payload: Any, *, compact: bool = False, sort_keys: bool = True,
               durable: bool = False) -> None:
    """Persist JSON atomically; NaN and infinity are never valid records."""
    with atomic_destination(path, durable=durable) as temporary:
        formatting = {"separators": (",", ":")} if compact else {"indent": 2}
        content = json.dumps(payload, sort_keys=sort_keys, allow_nan=False, **formatting) + "\n"
        if path.suffix == ".gz":
            temporary.write_bytes(gzip.compress(content.encode("utf-8"), compresslevel=6, mtime=0))
        else:
            temporary.write_text(content, encoding="utf-8")


def read_json(path: Path) -> Any:
    """Read plain JSON or a gzip-compressed JSON record."""
    if path.suffix != ".gz":
        return json.loads(path.read_text(encoding="utf-8"))
    try:
        return json.loads(gzip.decompress(path.read_bytes()))
    except (EOFError, gzip.BadGzipFile, zlib.error) as exc:
        raise ValueError(f"Invalid gzip record: {path}") from exc


def fingerprint(payload: Any) -> str:
    """Hash a canonical JSON representation, independent of dictionary order."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def file_digest(path: Path) -> str:
    """Hash file contents without loading the whole file into memory."""
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()
