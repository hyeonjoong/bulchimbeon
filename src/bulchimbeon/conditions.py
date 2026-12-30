"""What must be true after the run: files, commands, and what must not have changed.

"New" is judged by comparing each file with how it was before the run, not by comparing its time
with the clock, so a clock that jumps cannot make an old file look new.
"""

from __future__ import annotations

import csv
import glob
import hashlib
import io
import json
import os
import re
import subprocess
from datetime import datetime
from pathlib import Path

from .job import CommandRule, FileRule, Job, count

READ_LIMIT = 64 * 1024 * 1024
HASH_LIMIT = 16 * 1024 * 1024
MANY = 20_000
OLD_LIMIT = 256 * 1024 * 1024  # read at most this much before a run to know old contents again


class TooMany(Exception):
    pass


def with_date(text: str, started: datetime) -> str:
    return text.replace("{date}", started.strftime("%Y-%m-%d"))


def matches(folder: Path, pattern: str) -> list[Path]:
    path = Path(pattern).expanduser()
    path = path if path.is_absolute() else folder / path
    if path.exists() or not glob.has_magic(pattern):
        return [path] if path.is_file() else []
    root = "" if Path(pattern).expanduser().is_absolute() else glob.escape(str(folder)) + os.sep
    return sorted(Path(p) for p in glob.glob(root + os.path.expanduser(pattern), recursive=True) if Path(p).is_file())


def mark(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.stat()
        return info.st_mtime_ns, info.st_size, info.st_ino
    except OSError:
        return None


def marks(job: Job, started: datetime) -> dict[Path, tuple[int, int, int] | None]:
    return {path: mark(path) for rule in job.files for path in matches(job.folder, with_date(rule.path, started))}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def old_contents(job: Job, started: datetime) -> dict[str, Path]:
    """Contents before the run of the files a rule names, of those for other dates, and of files of the same kind beside them."""
    found: set[Path] = set()
    for rule in job.files:
        if rule.new:
            found.update(matches(job.folder, with_date(rule.path, started)))
            any_date = Path(rule.path.replace("{date}", "*"))
            found.update(matches(job.folder, str(any_date)))
            if not glob.has_magic(str(any_date.parent)):
                found.update(matches(job.folder, str(any_date.parent / f"*{any_date.suffix}")))
    old: dict[str, Path] = {}
    total = 0
    for (_, size, _), path in sorted(((m, p) for p in found if (m := mark(p))), reverse=True):  # the newest first
        if 0 < size <= HASH_LIMIT and total + size <= OLD_LIMIT:
            total += size
            try:
                old[digest(path)] = path
            except OSError:
                pass
    return old


def same_as(path: Path, old: dict[str, Path]) -> Path | None:
    """The file that held the same contents before the run, if there was one."""
    try:
        return old.get(digest(path)) if old and path.stat().st_size <= HASH_LIMIT else None
    except OSError:
        return None


def file_problem(path: Path, rule: FileRule) -> str | None:
    """The first thing wrong with this file, or None."""
    size = path.stat().st_size
    if size == 0 and rule.larger_than is None:
        return "is empty"
    if rule.larger_than is not None and size <= rule.larger_than:
        return f"has {count(size, 'byte')}, must have more than {rule.larger_than:,}"
    if not (rule.contains or rule.lacks or rule.format):
        return None
    if size > READ_LIMIT:
        return f"is too large to read ({size:,} bytes)"
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        return "is not UTF-8 text"
    if rule.contains and not re.search(rule.contains, text):
        return f"does not hold the pattern {rule.contains}"
    if rule.lacks and re.search(rule.lacks, text):
        return f"holds the pattern {rule.lacks}, which it must not"
    if rule.format:
        try:
            rows = count_rows(text, rule.format)
        except (ValueError, csv.Error, RecursionError) as error:
            return f"is not valid {rule.format.upper()}: {error}"
        if rule.rows is not None and rows is None:
            return "is JSON but not a list, so it has no rows to count"
        if rule.rows is not None and rows < rule.rows:
            return f"has {count(rows, 'row')}, needs at least {rule.rows:,}"
    return None


def count_rows(text: str, kind: str) -> int | None:
    if kind == "json":
        value = json.loads(text)
        return len(value) if isinstance(value, list) else None
    if kind == "jsonl":
        return sum(1 for line in text.split("\n") if line.strip() and json.loads(line) is not Ellipsis)
    csv.field_size_limit(READ_LIMIT)
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    header = next((row for row in reader if row), None)
    if header is None:
        raise ValueError("it is empty")
    rows = 0
    for row in reader:
        if row:
            rows += 1
            if len(row) != len(header):
                raise ValueError(f"line {reader.line_num} has {count(len(row), 'field')}, the header has {len(header)}")
    return rows


def judge_file(job: Job, rule: FileRule, before: dict[Path, tuple[int, int, int] | None] | None, started: datetime) -> tuple[str | None, list[Path]]:
    """The problem (or None) and the files that meet the rule. before=None leaves "new" out, for bulchimbeon check."""
    name = with_date(rule.path, started)
    found = matches(job.folder, name)
    if not found:
        return f"{name} does not exist", []
    if rule.new and before is not None:
        found = [p for p in found if mark(p) != before.get(p)]
        if not found:
            return f"{name} was not written during this run", []
    good, problem = [], None
    for path in found:
        try:
            wrong = file_problem(path, rule)
        except OSError as error:
            wrong = f"cannot be read: {error.strerror}"
        if wrong is None:
            good.append(path)
        else:
            problem = f"{path.name if glob.has_magic(name) else name} {wrong}"
    return (None, good) if good else (problem, [])


def judge_command(job: Job, rule: CommandRule) -> str | None:
    name = " ".join(rule.run)[:80]
    try:
        done = subprocess.run(rule.run, cwd=job.folder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=rule.seconds)
    except subprocess.TimeoutExpired:
        return f"the command {name} did not end within {rule.seconds:g} s"
    except OSError as error:
        return f"the command {name} did not start: {error.strerror or error}"
    if done.returncode == 0:
        return None
    last = done.stdout.decode("utf-8", "replace").strip().splitlines()[-1:]
    return f"the command {name} ended with exit code {done.returncode}" + (f": {last[0][:120]}" if last else "")


def picture(path: Path) -> str:
    link = f"link {os.readlink(path)} " if path.is_symlink() else ""
    if link and not path.is_file():
        return link
    info = path.stat()
    if info.st_size > HASH_LIMIT:
        return f"{link}{info.st_size} {info.st_mtime_ns}"
    return link + digest(path)


def roots(job: Job, entry: str, started: datetime) -> list[Path]:
    root = Path(with_date(entry, started)).expanduser()
    root = root if root.is_absolute() else job.folder / root
    if root.exists() or root.is_symlink() or not glob.has_magic(entry):
        return [root]
    return [Path(p) for p in glob.glob(str(root), recursive=True)]


def absent(job: Job, started: datetime) -> list[str]:
    """Names under unchanged that match nothing, which may be a typing mistake."""
    return [entry for entry in job.unchanged if not any(p.exists() or p.is_symlink() for p in roots(job, entry, started))]


def snapshot(job: Job, started: datetime) -> dict[str, str]:
    """The contents of everything under unchanged. Folders named .git are left out: git rewrites its index when it only looks."""
    seen: dict[str, str] = {}

    def add(path: Path) -> None:
        if len(seen) >= MANY:
            raise TooMany(f"unchanged covers more than {MANY:,} files; name smaller folders")
        try:
            seen[str(path)] = picture(path)
        except OSError as error:
            seen[str(path)] = f"unreadable {error.errno}"

    for entry in job.unchanged:
        for start in roots(job, entry, started):
            if start.is_dir():
                if start.is_symlink():
                    add(start)
                for folder, folders, files in os.walk(start):
                    folders[:] = [f for f in folders if f != ".git"]
                    for file in files + [f for f in folders if Path(folder, f).is_symlink()]:  # a linked folder below is not entered
                        add(Path(folder, file))
            elif start.exists() or start.is_symlink():
                add(start)
    return seen


def difference(job: Job, before: dict[str, str], after: dict[str, str]) -> str | None:
    changes = []
    for path in sorted(before.keys() | after.keys()):
        if before.get(path) != after.get(path):
            what = "added" if path not in before else "removed" if path not in after else "changed"
            try:
                shown = Path(path).relative_to(job.folder)
            except ValueError:
                shown = Path(path)
            changes.append(f"{shown.as_posix()} was {what}")
    if not changes:
        return None
    more = f" and {len(changes) - 3} more" if len(changes) > 3 else ""
    return "must not change, but " + ", ".join(changes[:3]) + more
