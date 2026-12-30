"""The command line."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__
from .answer import tidy
from .conditions import TooMany, judge_command, judge_file, snapshot
from .entries import KINDS
from .job import EXAMPLE, JobError, count, read_job
from .runner import run_job
from .schedule import next_due, say_length
from .store import Store, home_folder

EXIT = {"ok": 0, "failed": 1, "interrupted": 1, "skipped": 3}


def say_cost(cost: float | None) -> str:
    if cost is None:
        return "cost unknown"
    return f"${cost:.4f}" if 0 < cost < 0.01 else f"${cost:.2f}"


def show(record: dict[str, Any]) -> str:
    cost = say_cost(record.get("cost_usd"))
    lines = [f"{record['job']}: {record['result']}: {record['reason']}"]
    if "tries" in record:
        lines.append(f"  {say_length(record['seconds'])}, {cost}, {record['tries']} {'try' if record['tries'] == 1 else 'tries'}")
    lines += [f"  note: {n}" for n in record.get("notes", [])]
    lines += [f"  file: {tidy(f)}" for f in record.get("files", [])]
    if record.get("transcript"):
        lines.append(f"  transcript: {record['transcript']}")
    return "\n".join(lines)


def do_run(store: Store, args: argparse.Namespace) -> int:
    record = run_job(store, args.job)
    print(show(record))
    return EXIT[record["result"]]


def do_check(store: Store, args: argparse.Namespace) -> int:
    """Test the job file and its conditions as things stand now, without starting the agent."""
    job = read_job(store.job_path(args.job))
    now = datetime.now().astimezone()
    lines: list[tuple[bool, str]] = []
    lines.append((job.folder.is_dir(), f"folder {job.folder}"))
    beside = job.folder / job.command[0]
    found = shutil.which(job.command[0]) or (beside if beside.is_file() else None)
    lines.append((bool(found), f"agent program {job.command[0]}" + ("" if found else " was not found")))
    if job.folder.is_dir():
        for rule in job.files:
            problem, good = judge_file(job, rule, None, now)
            later = " (whether it is new can only be judged after a run)" if rule.new else ""
            lines.append((not problem, problem or f"{good[0]}{later}"))
        for rule in job.commands:
            problem = judge_command(job, rule)
            lines.append((not problem, problem or f"command {' '.join(rule.run)[:80]}"))
        if job.unchanged:
            try:
                covered = len(snapshot(job, now))
                lines.append((covered > 0, f"unchanged covers {count(covered, 'file')}"))
            except TooMany as error:
                lines.append((False, str(error)))
    for good, text in lines:
        print(f"  {'yes' if good else 'no ':3}  {text}")
    if not job.files and not job.commands:
        print("  note: no [[file]] and no [[command]], so only the wording of the answer would be judged")
    bad = sum(not good for good, _ in lines)
    print(f"{job.name}: the job file is valid. {len(lines) - bad} of {len(lines)} hold now.")
    if bad:
        print("Files the agent has yet to write cannot hold before the first run.")
    return 1 if bad else 0


def short_time(epoch: float) -> str:
    try:
        return datetime.fromtimestamp(epoch).strftime("%m-%d %H:%M")
    except (ValueError, OSError, OverflowError):
        return "?"


def status_rows(store: Store, now: float) -> list[dict[str, Any]]:
    records = store.records()
    names = {p.stem: p for p in store.jobs.glob("*.toml")}
    rows = []
    for name in sorted(names.keys() | {r["job"] for r in records}):
        judged = [r for r in records if r["job"] == name and r.get("result") != "skipped"]
        good = [r for r in judged if r.get("result") == "ok"]
        last = judged[-1] if judged else None
        row: dict[str, Any] = {"job": name, "last": last and last["epoch"], "result": last["result"] if last else "never run"}
        row["last_good"] = good[-1]["epoch"] if good else None
        row["reason"] = last.get("reason", "") if last and last["result"] != "ok" else ""
        row["overdue"] = None
        lock = store.lock(name)
        if store.running(name).exists():
            if lock.take():
                lock.free()
                row["result"], row["reason"] = "interrupted", "bulchimbeon was killed during the last run; the next run cleans up"
            else:
                row["result"], row["reason"] = "running", ""
        try:
            schedule = read_job(names[name]).schedule if name in names else None
        except JobError as error:
            schedule, row["result"], row["reason"] = None, "bad file", str(error)
        if schedule:
            if good and good[-1]["epoch"] > now + 60:
                row["reason"] = row["reason"] or "the last good run lies in the future: did the clock change?"
            elif good:
                due = next_due(schedule, good[-1]["epoch"])
                if now > due + schedule.grace:
                    row["overdue"] = now - due
            elif row["result"] == "never run":
                row["reason"] = "has a schedule but never ran"
        row["fine"] = row["overdue"] is None and row["result"] in ("ok", "running") and not row["reason"]
        rows.append(row)
    return rows


def do_status(store: Store, args: argparse.Namespace) -> int:
    rows = status_rows(store, time.time())
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    elif not rows:
        print(f"No jobs in {store.jobs}. Write one with: bulchimbeon new NAME")
    else:
        table = [["JOB", "LAST RUN", "RESULT", "LAST GOOD", "OVERDUE"]]
        for r in rows:
            late = "" if r["overdue"] is None else say_length(r["overdue"])
            table.append([r["job"], short_time(r["last"]) if r["last"] else "-", r["result"], short_time(r["last_good"]) if r["last_good"] else "never", late])
        widths = [max(len(line[i]) for line in table) for i in range(5)]
        for index, line in enumerate(table):
            print("  ".join(cell.ljust(w) for cell, w in zip(line, widths, strict=True)).rstrip())
            if index and rows[index - 1]["reason"]:
                print(f"    {rows[index - 1]['reason'][:200]}")
    return 0 if all(r["fine"] for r in rows) else 1


def do_new(store: Store, args: argparse.Namespace) -> int:
    if not re.fullmatch(r"\w[\w-]*", args.job):
        raise JobError("a job name may hold letters, digits, - and _ only")
    store.make()
    path = store.job_path(args.job)
    path.parent.mkdir(parents=True, exist_ok=True)
    folder = json.dumps(str(Path.cwd()), ensure_ascii=False)
    text = EXAMPLE.replace('folder = "."                        # where the agent works; relative to this file', f"folder = {folder}  # where the agent works")
    try:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        raise JobError(f"{path} exists already; it was not changed") from None
    print(f"{path}\nEdit it, then: bulchimbeon check {args.job}")
    return 0


def do_entry(store: Store, args: argparse.Namespace) -> int:
    print(KINDS[args.kind](store, read_job(store.job_path(args.job))), end="")
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="bulchimbeon", description="Run one unattended agent job and judge whether it really did its work.")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--home", help="folder for jobs, log and transcripts (default: BULCHIMBEON_HOME or ~/.bulchimbeon)")
    commands = parser.add_subparsers(dest="name", required=True, metavar="COMMAND")
    for name, function, text in (
        ("run", do_run, "run a job and judge it; exit code 0 good, 1 failed, 2 wrong use, 3 skipped"),
        ("check", do_check, "test the job file and the conditions without running the agent"),
        ("new", do_new, "write a commented example job"),
    ):
        command = commands.add_parser(name, help=text, description=text)
        command.add_argument("job", help="job name, or the path of a .toml file")
        command.set_defaults(function=function)
    status = commands.add_parser("status", help="show all jobs; exit code 1 if one failed, is overdue or never ran")
    status.add_argument("--json", action="store_true")
    status.set_defaults(function=do_status)
    entry = commands.add_parser("entry", help="print a cron, launchd or systemd entry; nothing is installed")
    entry.add_argument("kind", choices=sorted(KINDS))
    entry.add_argument("job")
    entry.set_defaults(function=do_entry)
    args = parser.parse_args(argv)
    try:
        return args.function(Store(home_folder(args.home)), args)
    except JobError as error:
        print(f"bulchimbeon: {error}", file=sys.stderr)
        return 2
