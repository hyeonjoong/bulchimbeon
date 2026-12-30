"""The home folder: job files, one log for all jobs, locks and transcripts."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any


def home_folder(given: str | None = None) -> Path:
    return Path(given or os.environ.get("BULCHIMBEON_HOME") or Path.home() / ".bulchimbeon").expanduser().absolute()


class Lock:
    """A lock held by the operating system. It goes away with its holder, so a stale lock cannot exist."""

    def __init__(self, path: Path):
        self.path, self.handle = path, None

    def take(self, wait: float = 0) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        end = time.monotonic() + wait
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.handle = handle
                return True
            except OSError:
                if time.monotonic() >= end:
                    handle.close()
                    return False
                time.sleep(0.05)

    def free(self) -> None:
        if self.handle:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            self.handle.close()
            self.handle = None


class Store:
    def __init__(self, home: Path):
        self.home = home
        self.jobs, self.log = home / "jobs", home / "runs.jsonl"

    def make(self) -> None:
        """Transcripts may hold secrets, so a new home folder is closed to other users."""
        self.home.parent.mkdir(parents=True, exist_ok=True)
        self.home.mkdir(mode=0o700, exist_ok=True)

    def job_path(self, name: str) -> Path:
        """A job by name, or by the path of its file."""
        if name.endswith(".toml"):
            return Path(name).expanduser().absolute()
        return self.jobs / f"{name}.toml"

    def lock(self, job: str) -> Lock:
        return Lock(self.home / "locks" / f"{job}.lock")

    def running(self, job: str) -> Path:
        return self.home / "locks" / f"{job}.running.json"

    def transcripts(self, job: str) -> Path:
        folder = self.home / "transcripts" / job
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def append(self, record: dict[str, Any]) -> None:
        self.make()
        lock = Lock(self.home / "locks" / "runs.jsonl.lock")
        lock.take(wait=30)  # write even without it: a line at risk is better than no line
        try:
            with self.log.open("a+b") as handle:
                line = json.dumps(record, ensure_ascii=False).encode("utf-8", "replace") + b"\n"
                if handle.tell():
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":  # an earlier writer was cut off in the middle of its line
                        line = b"\n" + line
                handle.write(line)
        finally:
            lock.free()

    def records(self) -> list[dict[str, Any]]:
        try:
            text = self.log.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return []
        found = []
        for line in text.split("\n"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and isinstance(value.get("job"), str) and isinstance(value.get("epoch"), (int, float)):
                found.append(value)
        return found

    def last(self, job: str) -> dict[str, Any] | None:
        """The last judged run. Skipped starts do not count."""
        return next((r for r in reversed(self.records()) if r["job"] == job and r.get("result") != "skipped"), None)


def write_whole(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fresh = path.with_suffix(".tmp")
    fresh.write_text(json.dumps(value), encoding="utf-8")
    os.replace(fresh, path)
