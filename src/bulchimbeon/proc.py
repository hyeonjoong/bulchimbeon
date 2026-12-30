"""Start the agent, watch it, and end it together with everything it started.

Agents start shells in sessions of their own, so ending one process group is not enough. While the
agent runs, a look at the process list every few seconds keeps a record of all descendants and
their groups, so that children whose parent has already ended are found as well.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

WINDOWS = os.name == "nt"
LOOK_EVERY = 3.0
PATIENCE = 5.0


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def start_mark(pid: int, shown: str, boot: str) -> str:
    """On Linux ps works the start time out from the clock, so it moves when the clock is set. The ticks since boot do not."""
    if boot:
        try:
            return f"{boot} {Path(f'/proc/{pid}/stat').read_text(errors='replace').rpartition(')')[2].split()[19]}"
        except (OSError, IndexError):
            pass
    return shown


def process_list() -> dict[int, tuple[int, int, str]]:
    """pid -> parent, group, mark of the start. Empty where ps is missing (Windows, very small containers)."""
    if WINDOWS:
        return {}
    try:
        env = {**os.environ, "LC_ALL": "C", "TZ": "UTC"}
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,stat=,lstart="], capture_output=True, text=True, timeout=20, env=env).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    boot = boot_id() if sys.platform == "linux" else ""
    found = {}
    for line in out.splitlines():
        parts = line.split(None, 4)
        if len(parts) == 5 and not parts[3].startswith("Z") and all(p.isdigit() for p in parts[:3]):
            found[int(parts[0])] = (int(parts[1]), int(parts[2]), start_mark(int(parts[0]), parts[4].strip(), boot))
    return found


class Tree:
    """A process and its descendants, remembered as pid and start time, so a reused pid is never taken for ours."""

    def __init__(self, known: dict[int, str], groups: set[int]):
        self.known, self.groups = known, groups

    def look(self) -> bool:
        """Update the record. True if it changed."""
        now = process_list()
        if not now:
            return False
        never = {os.getpid(), os.getppid(), 0, 1}
        ours = {p for p, start in self.known.items() if p in now and (start == now[p][2] or not start)} - never
        # A number stays taken while its group lives. A leader we did not see before means that the group ended and the number was reused.
        groups = {g for g in self.groups if g not in now or g in ours}
        grown = True
        while grown:
            grown = False
            groups |= {now[p][1] for p in ours} - {os.getpgrp(), 0, 1}
            for pid, (parent, group, _) in now.items():
                if (parent in ours or group in groups) and pid not in ours and pid not in never:
                    ours.add(pid)
                    grown = True
        fresh = {p: now[p][2] for p in ours}
        changed = fresh != self.known
        self.known, self.groups = fresh, {now[p][1] for p in ours} - {os.getpgrp(), 0, 1}
        return changed

    def send(self, number: int) -> None:
        for group in self.groups:
            try:
                os.killpg(group, number)
            except OSError:
                pass
        for pid in self.known:
            try:
                os.kill(pid, number)
            except OSError:
                pass

    def end(self) -> int:
        """End all of it: a polite signal, then one that cannot be ignored. Returns how many processes were left."""
        self.look()
        count = len(self.known)
        if not count:
            return 0
        self.send(signal.SIGTERM)
        until = time.monotonic() + PATIENCE
        while self.known and time.monotonic() < until:
            time.sleep(0.1)
            if not process_list():
                break
            self.look()
        for _ in range(20):  # a dying process may still start another one
            if not self.known:
                break
            self.send(signal.SIGKILL)
            time.sleep(0.1)
            if not process_list():
                break
            self.look()
        return count


class Agent:
    """One started agent. on_change gets the record of processes, so that the next run can clean up if this one is killed."""

    def __init__(self, command: list[str], folder: Path, stdin: Path, out: Path, err: Path, on_change: Callable[[Tree], None]):
        extra = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}
        with stdin.open("rb") as i, out.open("wb") as o, err.open("wb") as e:
            self.process = subprocess.Popen(command, cwd=folder, stdin=i, stdout=o, stderr=e, **extra)
        self.out, self.err, self.on_change = out, err, on_change
        self.tree = Tree({self.process.pid: ""}, set() if WINDOWS else {self.process.pid})
        try:
            self.tree.look()
            on_change(self.tree)
        except BaseException:
            self.end()
            raise

    def wait(self, seconds: float, most_bytes: float) -> str | None:
        """None if the agent ended by itself, otherwise why it has to be ended."""
        end = time.monotonic() + seconds
        next_look = time.monotonic() + 0.5
        pause = 0.02
        while self.process.poll() is None:
            now = time.monotonic()
            if now >= end:
                return "time"
            if self.out.stat().st_size + self.err.stat().st_size > most_bytes:
                return "output"
            if now >= next_look:
                next_look = now + LOOK_EVERY
                if self.tree.look():
                    self.on_change(self.tree)
            time.sleep(min(pause, max(0.0, end - now)))
            pause = min(pause * 1.5, 0.5)
        return None

    def end(self) -> int:
        """End what is still running. Returns how many processes that was."""
        if WINDOWS:
            alive = self.process.poll() is None
            if alive:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.process.pid)], capture_output=True, timeout=30)
            self.process.wait(30)
            return int(alive)
        if process_list():
            count = self.tree.end()
        else:  # no usable ps here: end the group and hope that nothing left it
            try:
                self.process.poll()
                os.killpg(self.process.pid, signal.SIGKILL)
                count = 1
            except OSError:
                count = 0
        self.process.wait(30)
        return count
