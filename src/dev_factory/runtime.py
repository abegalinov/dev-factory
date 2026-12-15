"""Ephemeral runtime concerns: the process lock, host resource checks, structured logging."""

import fcntl
import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_STANDARD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


class AlreadyRunning(RuntimeError):
    pass


@dataclass(frozen=True)
class HostResources:
    available_mb: int
    total_mb: int
    load1: float
    cpus: int


def host_resources() -> HostResources:
    meminfo: dict[str, int] = {}
    with open("/proc/meminfo", encoding="ascii") as stream:
        for line in stream:
            key, value = line.split(":", 1)
            meminfo[key] = int(value.split()[0])  # kB
    return HostResources(
        available_mb=meminfo["MemAvailable"] // 1024,
        total_mb=meminfo["MemTotal"] // 1024,
        load1=os.getloadavg()[0],
        cpus=os.cpu_count() or 1,
    )


def busy_reason(res: HostResources, min_available_mb: int, max_load_per_cpu: float) -> str | None:
    """Why heavy work should wait, or None if the host has headroom."""
    if res.available_mb < min_available_mb:
        return f"only {res.available_mb} MB memory available (need {min_available_mb})"
    if res.load1 > max_load_per_cpu * res.cpus:
        return f"load {res.load1:.1f} exceeds {max_load_per_cpu} per CPU on {res.cpus} CPUs"
    return None


def state_dir() -> Path:
    """Locks and the agent queue, shared by every config and runtime_root this account runs
    with, so a trial config and the timer's config never work on an issue at the same time."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "dev-factory"


def host_lock_path(kind: str) -> Path:
    """One lock per kind of pass ("steps" or "agents"): the two may run side by side, each
    issue having its own lock; a full pass takes both."""
    return state_dir() / f"{kind}.lock"


class IssueLocks:
    """Non-blocking per-issue locks: whoever works on an issue holds its lock; everyone else
    leaves the issue alone until the next pass. The kernel releases them if the process dies."""

    def __init__(self, directory: Path):
        self.directory = directory
        self._held: dict[str, int] = {}

    def acquire(self, project_id: str, issue: int) -> bool:
        key = f"{project_id}-{issue}"
        if key in self._held:
            return True
        self.directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.directory / f"{key}.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self._held[key] = fd
        return True

    def release(self, project_id: str, issue: int) -> None:
        fd = self._held.pop(f"{project_id}-{issue}", None)
        if fd is not None:
            os.close(fd)

    def release_all(self) -> None:
        for fd in self._held.values():
            os.close(fd)
        self._held.clear()


def write_queue(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(entries) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_queue(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return []
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


@contextmanager
def process_lock(path: Path) -> Iterator[None]:
    """Non-blocking exclusive lock. The kernel releases it if the process dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AlreadyRunning(f"another dev-factory run holds {path}") from exc
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        yield
    finally:
        os.close(fd)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="seconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        entry.update({k: v for k, v in vars(record).items() if k not in _STANDARD_ATTRS})
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging(level: str) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
