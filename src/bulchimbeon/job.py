"""The job file: read it, refuse what is wrong in it, and say what is wrong in plain words.

An unknown key is an error. A misspelled condition that is silently ignored would be a condition nobody checks.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_COMMAND = ["claude", "-p", "--output-format", "json"]
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DURATION = re.compile(r"([0-9]{1,6})(m|h|d)")
CLOCK = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")


class JobError(Exception):
    pass


def count(number: int, word: str) -> str:
    many = word + ("es" if word.endswith("s") else "s")
    return f"{number:,} {word if number == 1 else many}"


@dataclass
class FileRule:
    path: str
    new: bool = True
    larger_than: int | None = None
    contains: str | None = None
    lacks: str | None = None
    format: str | None = None
    rows: int | None = None


@dataclass
class CommandRule:
    run: list[str]
    seconds: float = 60


@dataclass
class Schedule:
    every: int | None = None  # seconds
    at: list[tuple[int, int]] = field(default_factory=list)
    days: list[int] = field(default_factory=lambda: list(range(7)))
    grace: int = 3600


@dataclass
class Job:
    name: str
    path: Path
    folder: Path
    prompt: str
    command: list[str]
    prompt_as: str = "stdin"
    minutes: float = 30
    cost_usd: float | None = None
    output_mb: float = 200
    times: int = 0
    wait_seconds: float = 60
    max_wait_minutes: float = 360
    safe: bool = False
    files: list[FileRule] = field(default_factory=list)
    commands: list[CommandRule] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    fail_phrases: list[str] = field(default_factory=list)
    must_contain: list[str] = field(default_factory=list)
    default_phrases: bool = True
    schedule: Schedule | None = None
    notice: list[str] = field(default_factory=list)


class Table:
    """One table of the file. Every key must be asked for; what is left at the end is a typo."""

    def __init__(self, data: Any, where: str):
        if not isinstance(data, dict):
            raise JobError(f"{where} must be a table")
        self.data, self.where = dict(data), where

    def take(self, key: str, kind: str, default: Any = None) -> Any:
        if key not in self.data:
            return default
        value = self.data.pop(key)
        good = {
            "text": isinstance(value, str) and value != "",
            "yes/no": isinstance(value, bool),
            "whole number": isinstance(value, int) and not isinstance(value, bool) and value >= 0,
            "number": isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 1e9,
            "list of texts": isinstance(value, list) and all(isinstance(v, str) for v in value),
            "command": isinstance(value, list) and bool(value) and all(isinstance(v, str) for v in value),
        }[kind]
        if not good:
            hint = ' such as ["python3", "check.py"]' if kind == "command" else ""
            raise JobError(f"{self.where} {key} must be a {kind}{hint}, not {value!r}")
        return value

    def pattern(self, key: str) -> str | None:
        value = self.take(key, "text")
        if value is not None:
            check_pattern(value, f"{self.where} {key}")
        return value

    def end(self) -> None:
        if self.data:
            raise JobError(f"{self.where} does not know: {', '.join(sorted(self.data))}")


def check_pattern(value: str, where: str) -> None:
    try:
        re.compile(value)
    except re.error as error:
        raise JobError(f"{where} is not a valid regular expression: {error}") from None


def seconds_of(text: str, where: str) -> int:
    match = DURATION.fullmatch(text)
    if not match or int(match[1]) == 0:
        raise JobError(f'{where} must look like "30m", "6h" or "1d", not {text!r}')
    return int(match[1]) * {"m": 60, "h": 3600, "d": 86400}[match[2]]


def read_schedule(data: Any) -> Schedule:
    table = Table(data, "[schedule]")
    every, at, days, grace = table.take("every", "text"), table.take("at", "list of texts"), table.take("days", "list of texts"), table.take("grace", "text")
    table.end()
    if (every is None) == (not at):
        raise JobError('[schedule] needs either every = "6h" or at = ["07:00"], one of the two')
    if every:
        if days:
            raise JobError("[schedule] days goes with at, not with every")
        length = seconds_of(every, "[schedule] every")
        return Schedule(every=length, grace=seconds_of(grace, "[schedule] grace") if grace else min(3600, length))
    times = []
    for text in at:
        match = CLOCK.fullmatch(text)
        if not match:
            raise JobError(f'[schedule] at must hold times such as "07:00", not {text!r}')
        times.append((int(match[1]), int(match[2])))
    for day in days or []:
        if day not in DAYS:
            raise JobError(f"[schedule] days must be from {', '.join(DAYS)}, not {day!r}")
    numbers = sorted({DAYS.index(d) for d in days}) if days else list(range(7))
    return Schedule(at=sorted(set(times)), days=numbers, grace=seconds_of(grace, "[schedule] grace") if grace else 3600)


def read_file_rule(data: Any, number: int) -> FileRule:
    table = Table(data, f"[[file]] number {number}")
    path = table.take("path", "text")
    if not path:
        raise JobError(f"{table.where} needs a path")
    rule = FileRule(path, table.take("new", "yes/no", True), table.take("larger_than", "whole number"), table.pattern("contains"), table.pattern("lacks"))
    rule.format, rule.rows = table.take("format", "text"), table.take("rows", "whole number")
    table.end()
    if rule.format not in (None, "json", "jsonl", "csv"):
        raise JobError(f"{table.where} format must be json, jsonl or csv, not {rule.format!r}")
    if rule.rows is not None and rule.format is None:
        raise JobError(f"{table.where} rows needs a format: json, jsonl or csv")
    return rule


def read_job(path: Path) -> Job:
    name = path.stem
    if not re.fullmatch(r"\w[\w-]*", name):
        raise JobError(f"a job name may hold letters, digits, - and _ only, not {name!r}")
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise JobError(f"no job file {path}. bulchimbeon new {name} writes an example") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise JobError(f"cannot read {path}: {error}") from None
    top = Table(data, "the job file")
    agent = Table(top.data.pop("agent", {}), "[agent]")
    prompt, prompt_file = agent.take("prompt", "text"), agent.take("prompt_file", "text")
    folder = Path(agent.take("folder", "text", str(path.parent))).expanduser()
    folder = folder if folder.is_absolute() else (path.parent / folder)
    if (prompt is None) == (prompt_file is None):
        raise JobError("[agent] needs either prompt or prompt_file, one of the two")
    if prompt_file:
        source = path.parent / Path(prompt_file).expanduser()
        try:
            prompt = source.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as error:
            raise JobError(f"cannot read the prompt file {source}: {error}") from None
    job = Job(name, path, folder, prompt, agent.take("command", "command", list(DEFAULT_COMMAND)), agent.take("prompt_as", "text", "stdin"))
    if job.prompt_as not in ("stdin", "argument"):
        raise JobError(f"[agent] prompt_as must be stdin or argument, not {job.prompt_as!r}")
    agent.end()

    limits = Table(top.data.pop("limits", {}), "[limits]")
    job.minutes = limits.take("minutes", "number", job.minutes)
    job.cost_usd = limits.take("cost_usd", "number")
    job.output_mb = limits.take("output_mb", "number", job.output_mb)
    limits.end()

    repeat = Table(top.data.pop("repeat", {}), "[repeat]")
    job.times = repeat.take("times", "whole number", 0)
    job.wait_seconds = repeat.take("wait_seconds", "number", job.wait_seconds)
    job.max_wait_minutes = repeat.take("max_wait_minutes", "number", job.max_wait_minutes)
    job.safe = repeat.take("safe", "yes/no", False)
    repeat.end()
    if job.times > 10:
        raise JobError("[repeat] times is at most 10")

    answer = Table(top.data.pop("answer", {}), "[answer]")
    job.fail_phrases = answer.take("fail_phrases", "list of texts", [])
    job.must_contain = answer.take("must_contain", "list of texts", [])
    job.default_phrases = answer.take("default_phrases", "yes/no", True)
    answer.end()
    for text in job.fail_phrases + job.must_contain:
        if not text.strip():
            raise JobError("[answer] holds an empty phrase")

    for number, item in enumerate(items(top, "file"), 1):
        job.files.append(read_file_rule(item, number))
    for number, item in enumerate(items(top, "command"), 1):
        table = Table(item, f"[[command]] number {number}")
        run = table.take("run", "command")
        if not run:
            raise JobError(f'{table.where} needs run = ["program", "argument"]')
        job.commands.append(CommandRule(run, table.take("seconds", "number", 60)))
        table.end()
    job.unchanged = top.take("unchanged", "list of texts", [])
    if "schedule" in top.data:
        job.schedule = read_schedule(top.data.pop("schedule"))
    if "notice" in top.data:
        notice = Table(top.data.pop("notice"), "[notice]")
        job.notice = notice.take("command", "command", [])
        if not job.notice:
            raise JobError('[notice] needs command = ["program", "argument"]')
        notice.end()
    top.end()
    return job


def items(top: Table, key: str) -> list[Any]:
    value = top.data.pop(key, [])
    if not isinstance(value, list):
        raise JobError(f"write [[{key}]] with double brackets")
    return value


EXAMPLE = """\
# One unattended agent job. Lines that start with # are off.
# An unknown key is an error, so a typing mistake cannot switch a check off.

# These files must be the same after the run as before it (relative to folder below).
# unchanged = ["src", "settings.json"]

[agent]
prompt = "Read notes.md and write a summary of at least five lines to reports/{date}.md"
# prompt_file = "prompt.txt"        # instead of prompt
folder = "."                        # where the agent works; relative to this file
# The prompt goes in on standard input, or as the last argument with prompt_as = "argument".
command = ["claude", "-p", "--output-format", "json", "--permission-mode", "acceptEdits"]
# prompt_as = "stdin"

[limits]
minutes = 30                        # then the agent and all it started are ended
cost_usd = 1.0                      # read from the agent's JSON after the run; it cannot stop a run halfway
# output_mb = 200

[repeat]
times = 0                           # repeats after a network failure or a usage limit, nothing else
# wait_seconds = 60
# max_wait_minutes = 360            # longest wait for a usage limit to reset
# safe = false                      # true: running twice does no harm, even if the first try got halfway

# What must be true afterwards. {date} is the day the run started, such as 2026-12-30.
[[file]]
path = "reports/{date}.md"          # * and ** work too
new = true                          # written during this run (this is the default)
larger_than = 200                   # bytes; without it the file must only not be empty
# contains = "(?m)^# "              # regular expression
# lacks = "TODO"
# format = "csv"                    # json, jsonl or csv
# rows = 10                         # at least; for csv the header line is not counted

# [[command]]
# run = ["python3", "check.py"]     # must end with exit code 0
# seconds = 60

[answer]
default_phrases = true              # "login required", "permission denied", "could not", in English and Korean
# fail_phrases = ["no data today"]  # always a failure, whatever the files say
# must_contain = ["DONE"]

# [schedule]                        # what status compares with, and what entry prints
# at = ["07:00"]
# days = ["mon", "tue", "wed", "thu", "fri"]
# every = "6h"                      # instead of at
# grace = "1h"

# [notice]                          # on failure and on recovery; the message comes on standard input
# command = ["mail", "-s", "night job", "me"]
"""
