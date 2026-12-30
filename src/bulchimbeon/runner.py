"""One guarded run: lock, start, watch, judge, repeat if that makes sense, log, notice."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .answer import Answer, default_phrase, failure_kind, own_phrase, read_answer, read_tail, reset_time, tidy
from .conditions import TooMany, absent, difference, judge_command, judge_file, marks, old_contents, same_as, snapshot
from .job import Job, JobError, count, read_job
from .proc import WINDOWS, Agent, Tree
from .schedule import missed, say_length, times_between
from .store import Store, write_whole


class Interrupted(BaseException):
    pass


@dataclass
class Try:
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    kind: str | None = None  # "network" or "usage limit" if the agent itself failed that way
    text: str = ""
    cost: float | None = None
    clean: bool = False


def say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def judge(job: Job, answer: Answer, code: int, before: dict, old: dict, untouched: dict, started: datetime) -> tuple[list[str], list[str], list[str]]:
    """Problems, notes and output files of a run whose agent ended by itself."""
    problems, notes, files = [], [], []
    if answer.is_error:
        problems.append("the agent reported an error" + (f": {' '.join(answer.text.split())[:140]}" if answer.text else ""))
    elif code != 0:
        problems.append(f"the agent ended with exit code {code}" + (f": {' '.join(answer.text.split())[:140]}" if answer.text else ""))

    changed = None
    if job.unchanged:  # before the commands below, which may write caches of their own
        try:
            changed = difference(job, untouched, snapshot(job, started))
        except TooMany as error:
            changed = str(error)

    proof = False  # only a file written in this run is proof: a command may have held before the run as well
    broken = False
    for rule in job.files:
        problem, good = judge_file(job, rule, before, started)
        files += [str(p) for p in good]
        if problem:
            problems.append(problem)
            broken = True
        elif rule.new:
            same = [same_as(p, old) for p in good]
            if None in same:
                proof = True
            else:  # touched, copied, or written again with the same result: nobody can tell, so it proves nothing
                notes.append(f"{good[0].name} holds the same contents as {same[0].name} before the run, so it does not prove new work")
    for rule in job.commands:
        problem = judge_command(job, rule)
        if problem:
            problems.append(problem)
            broken = True
    if changed:
        problems.append(changed)

    phrase = own_phrase(answer.text, job.fail_phrases)
    if phrase:
        problems.append(f'the answer says "{phrase}"')
    for text in job.must_contain:
        if own_phrase(answer.text, [text]) is None:
            problems.append(f'the answer does not say "{text}"')

    doubts = []
    if not answer.text:
        doubts.append("the agent gave no answer")
    hit = default_phrase(answer.text) if job.default_phrases else None
    if hit:
        doubts.append(f'the answer sounds like "{hit[0]}": {hit[1]}')
    if proof and not broken:  # the work is there, so a phrase alone does not make it a failure
        notes += doubts
    elif not problems or hit:
        problems += doubts
    if answer.refused:
        notes.append(f"refused: {count(answer.refused, 'tool call')}")
    return problems, notes, files


def program(command: list[str]) -> list[str]:
    """On Windows, find claude.cmd for claude."""
    return [shutil.which(command[0]) or command[0], *command[1:]] if WINDOWS else command


def one_try(store: Store, job: Job, stem: Path, old: dict, untouched: dict, started: datetime, record: dict[str, Any]) -> Try:
    result = Try()
    out, err, asked = stem.with_name(stem.name + ".out"), stem.with_name(stem.name + ".err"), stem.with_name(stem.name + ".prompt")
    prompt = job.prompt.replace("{date}", started.strftime("%Y-%m-%d"))
    asked.write_text(prompt if job.prompt_as == "stdin" else "", encoding="utf-8")
    command = job.command if job.prompt_as == "stdin" else [*job.command, prompt]
    record["transcript"] = str(out)
    before = marks(job, started)

    def remember(tree: Tree) -> None:
        write_whole(store.running(job.name), {"record": record, "processes": tree.known, "groups": sorted(tree.groups)})

    try:
        agent = Agent(program(command), job.folder, asked, out, err, remember)
    except OSError as error:
        result.problems.append(f"the agent did not start: {command[0]}: {error.strerror or error}")
        return result
    try:
        stopped = agent.wait(job.minutes * 60, job.output_mb * 1e6)
    finally:
        try:
            left = agent.end()
        except Interrupted:  # the stop signal came while ending; further ones are ignored by now
            agent.end()
            raise

    answer = read_answer(out)
    result.cost = answer.cost
    if stopped:
        why = f"time limit of {say_length(job.minutes * 60)} reached" if stopped == "time" else f"more than {job.output_mb:g} MB of output"
        result.problems.append(f"{why}; ended the agent and {count(max(0, left - 1), 'process')} it had started")
        return result
    if left:
        result.notes.append(f"ended {count(left, 'process')} the agent had left running")
    if not answer.text and not answer.is_json:
        answer.text = read_tail(err)[0].strip()[-2000:] if agent.process.returncode else ""
    code = agent.process.returncode
    result.problems, notes, result.files = judge(job, answer, code, before, old, untouched, started)
    result.notes += notes
    result.text = answer.text
    if answer.is_error or code != 0:
        result.kind = failure_kind(answer.text)
    result.clean = answer.did_nothing
    return result


def waiting_time(job: Job, kind: str, text: str, number: int) -> tuple[float, str | None]:
    """Seconds to wait before a repeat, or a reason not to wait."""
    if kind == "usage limit":
        now = time.time()
        reset = reset_time(text, now)
        if reset is None:
            return 0, "the usage limit message gives no reset time"
        wait = max(0.0, reset - now) + 30
        if wait > job.max_wait_minutes * 60:
            return 0, f"the usage limit resets in {say_length(reset - now)}, longer than max_wait_minutes"
        return wait, None
    return min(job.wait_seconds * 2 ** (number - 1), job.max_wait_minutes * 60), None


def sleep_until(moment: float) -> None:
    """Wait by the wall clock, so that a machine that slept in between does not wait too long."""
    end = time.monotonic() + moment - time.time()  # if the clock is set back, do not wait longer than planned
    while (left := min(moment - time.time(), end - time.monotonic())) > 0:
        time.sleep(min(left, 5))


def clean_up(store: Store, name: str) -> dict[str, Any] | None:
    """If the last run was killed without a word, end what it left running and log it. Call this with the lock held."""
    path = store.running(name)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        record = data["record"]
        tree = Tree({int(p): str(start) for p, start in data["processes"].items() if start}, set())
        epoch = float(record["epoch"])
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        path.unlink(missing_ok=True)
        return None
    left = 0 if WINDOWS else tree.end()
    reason = "bulchimbeon itself was killed during this run" + (f"; ended {count(left, 'process')} still running" if left else "")
    record.update(epoch=epoch, result="interrupted", reason=reason)
    store.append(record)
    path.unlink(missing_ok=True)
    return record


def notify(job: Job, record: dict[str, Any], before: dict[str, Any] | None) -> None:
    """Only on failure and on recovery. The text goes in on standard input, never into a command line."""
    good = record["result"] == "ok"
    if not job.notice or (good and (before is None or before.get("result") == "ok")):
        return
    word = "recovered" if good else record["result"]
    message = f"{job.name} {word}: {record['reason']}\ntranscript: {record.get('transcript', 'none')}\n"
    try:
        env = {**os.environ, "BULCHIMBEON_MESSAGE": message.replace("\0", " ")}
        quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        done = subprocess.run(program(job.notice), input=message.encode("utf-8", "replace"), env=env, timeout=20, **quiet)
        problem = f"exit code {done.returncode}" if done.returncode else None
    except (OSError, subprocess.SubprocessError) as error:
        problem = str(error)
    if problem:
        record["notice_problem"] = problem
        say(f"the notice command failed: {problem}")


def finish(store: Store, job: Job, record: dict[str, Any], previous: dict[str, Any] | None) -> None:
    record.update(reason=tidy(record["reason"]), notes=[tidy(n) for n in record["notes"]])
    notify(job, record, previous)
    store.append(record)
    store.running(job.name).unlink(missing_ok=True)


def run_job(store: Store, name: str) -> dict[str, Any]:
    """Run one job. Returns the record that was written to the log."""
    path = store.job_path(name)
    now = time.time()
    started = datetime.fromtimestamp(now).astimezone()
    if not path.exists() and store.last(path.stem) is None:  # a typing mistake must not become a job in the log
        read_job(path)
    record: dict[str, Any] = {"time": started.isoformat(timespec="seconds"), "epoch": now, "job": path.stem, "result": "failed", "reason": ""}
    try:
        job = read_job(path)
        if not job.folder.is_dir():
            raise JobError(f"the folder {job.folder} does not exist")
    except JobError as error:
        record["reason"] = tidy(f"job file: {error}")
        store.append(record)
        return record

    lock = store.lock(job.name)
    if not lock.take(wait=1):  # status holds the lock for an instant when it looks
        record.update(result="skipped", reason="the previous run is still going")
        store.append(record)
        return record
    try:
        return locked_run(store, job, record, started)
    finally:
        lock.free()


def locked_run(store: Store, job: Job, record: dict[str, Any], started: datetime) -> dict[str, Any]:
    clock = time.monotonic()
    killed = clean_up(store, job.name)
    if killed:
        notify(job, killed, None)
    previous = store.last(job.name)
    notes: list[str] = []
    if job.schedule and previous:
        gone = missed(job.schedule, previous["epoch"], record["epoch"])
        if gone:
            record["missed"] = gone
            notes.append(f"{gone} earlier {'run was' if gone == 1 else 'runs were'} missed")
        if job.schedule.at:
            due = times_between(job.schedule, previous["epoch"] + 60, record["epoch"])
            if due and record["epoch"] - due[-1] > job.schedule.grace:
                notes.append(f"started {say_length(record['epoch'] - due[-1])} late")
    if previous and previous["epoch"] > record["epoch"] + 60:
        notes.append("the clock is behind the last run")
    notes += [f"unchanged names {name}, which did not exist before the run" for name in absent(job, started)]

    def stop(number: int, frame: Any) -> None:
        for each in old:  # a second signal must not break the cleaning up
            signal.signal(each, signal.SIG_IGN)
        raise Interrupted(signal.Signals(number).name)

    signals = [getattr(signal, n) for n in ("SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK") if hasattr(signal, n)]
    old = {}
    try:
        for number in signals:
            if signal.getsignal(number) != signal.SIG_IGN:  # under nohup, SIGHUP stays ignored
                old[number] = signal.signal(number, stop)
    except ValueError:  # not in the main thread
        pass

    stem = f"{started:%Y%m%d-%H%M%S}-{os.getpid()}"
    costs: list[float] = []
    number, result, unknown_cost = 0, Try(), False
    try:
        untouched, known = snapshot(job, started), old_contents(job, started)
        while True:
            number += 1
            result = one_try(store, job, store.transcripts(job.name) / f"{stem}-{number}", known, untouched, started, record)
            if result.cost is None:
                unknown_cost = True
            else:
                costs.append(result.cost)
            over = job.cost_usd is not None and sum(costs) > job.cost_usd
            if not result.problems or not result.kind or not job.times or over:
                break
            if not result.clean and not job.safe:
                result.notes.append(f"not repeated after a {result.kind} failure: the agent may already have done something, and safe is not set")
                break
            if number > job.times:
                break
            wait, refusal = waiting_time(job, result.kind, result.text, number)
            if refusal:
                result.notes.append(f"not repeated: {refusal}")
                break
            say(f"{job.name}: {result.kind} failure, trying again in {say_length(wait)}")
            sleep_until(time.time() + wait)
        if job.cost_usd is not None:
            if sum(costs) > job.cost_usd:
                result.problems.append(f"it cost ${sum(costs):.2f}, the limit is ${job.cost_usd:.2f}")
            elif unknown_cost and not result.problems:
                result.problems.append("there is a cost limit, but the output names no cost (does the command ask for JSON?)")
        record["result"] = "failed" if result.problems else "ok"
    except TooMany as error:
        result.problems = [str(error)]
    except Interrupted as error:
        result = Try(problems=[f"stopped by {error}"])
        record["result"] = "interrupted"
    finally:
        for sig in old:  # from here on, nothing may stop the line in the log
            signal.signal(sig, signal.SIG_IGN)

    notes += result.notes
    unproven = "nothing in the answer speaks against it, but the job has no [[file]] or [[command]] that would prove the work"
    good = "all conditions met" if job.files or job.commands else unproven
    record["reason"] = "; ".join(result.problems) or good
    record.update(tries=number, cost_usd=round(sum(costs), 6) if costs else None, seconds=round(time.monotonic() - clock, 1), files=result.files, notes=notes)
    try:
        finish(store, job, record, previous)
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
    return record
