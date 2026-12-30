"""Every test runs a fake agent: a small Python script that behaves as told. No network and no real agent."""

import json
import os
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

from bulchimbeon.answer import default_phrase, failure_kind, read_answer, reset_time, tidy
from bulchimbeon.cli import main, say_cost, status_rows
from bulchimbeon.conditions import count_rows
from bulchimbeon.job import EXAMPLE, JobError, Schedule, read_job
from bulchimbeon.proc import Tree, process_list
from bulchimbeon.runner import sleep_until
from bulchimbeon.schedule import missed, next_due, say_length
from bulchimbeon.store import Store

POSIX = os.name != "nt"
posix_only = pytest.mark.skipif(not POSIX, reason="signals and process groups")


def reply(text="Done.", **more):
    value = {"type": "result", "subtype": "success", "is_error": False, "result": text, "total_cost_usd": 0.02, "num_turns": 3, "usage": {"output_tokens": 50}}
    return json.dumps({**value, **more})


class Post:
    """A home folder with one job called night."""

    def __init__(self, tmp_path):
        self.home, self.work = tmp_path / "home", tmp_path / "work"
        self.work.mkdir()
        self.store = Store(self.home)
        self.store.jobs.mkdir(parents=True)

    def job(self, agent, rest="", name="night", top="", limits=""):
        script = self.work / f"agent_{name}.py"
        script.write_text("import json, os, sys, time, subprocess, signal\n" + agent, encoding="utf-8")
        q = json.dumps
        agent_part = f'prompt = "work"\nfolder = {q(str(self.work))}\ncommand = [{q(sys.executable)}, {q(str(script))}]'
        text = f"{top}\n[agent]\n{agent_part}\n[limits]\nminutes = 1\n{limits}\n{rest}"
        (self.store.jobs / f"{name}.toml").write_text(text, encoding="utf-8")
        return self

    def run(self, name="night"):
        code = main(["--home", str(self.home), "run", name])
        return code, self.store.records()[-1]

    def start(self, name="night"):
        return subprocess.Popen(
            [sys.executable, "-P", "-m", "bulchimbeon", "--home", str(self.home), "run", name], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )


@pytest.fixture
def post(tmp_path):
    return Post(tmp_path)


def wait_for(test, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if test():
            return True
        time.sleep(0.05)
    return False


def alive(pid):
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


WRITES = f"open('report.md', 'w').write('a summary with enough words')\nprint({reply()!r})\n"
FILE = '[[file]]\npath = "report.md"\n'


# the verdict


def test_a_polite_failure_with_exit_code_0_is_a_failure(post, capsys):
    code, line = post.job(f"print({reply('I could not log in to the server, so I stopped here.')!r})", FILE).run()
    assert code == 1
    assert line["result"] == "failed"
    assert line["reason"] == 'report.md does not exist; the answer sounds like "login needed": I could not log in to the server, so I stopped here.'
    assert line["cost_usd"] == 0.02
    assert line["tries"] == 1
    assert "night: failed: report.md does not exist" in capsys.readouterr().out


def test_work_that_is_there_is_good(post):
    code, line = post.job(WRITES, FILE + "larger_than = 10\n").run()
    assert (code, line["result"], line["reason"]) == (0, "ok", "all conditions met")
    assert line["files"] == [str(post.work / "report.md")]
    assert Path(line["transcript"]).read_text(encoding="utf-8").strip() == reply()


def test_yesterdays_file_does_not_count_even_with_a_time_in_the_future(post):
    old = post.work / "report.md"
    old.write_text("from yesterday", encoding="utf-8")
    os.utime(old, (time.time() + 90000, time.time() + 90000))
    code, line = post.job(f"print({reply()!r})", FILE).run()
    assert (code, line["reason"]) == (1, "report.md was not written during this run")


def test_a_default_phrase_is_a_note_when_the_work_is_there_and_an_own_phrase_is_not(post):
    agent = f"open('report.md', 'w').write('x')\nprint({reply('Two links could not be opened. The rest is in the report.')!r})"
    code, line = post.job(agent, FILE).run()
    assert code == 0
    assert line["notes"] == ['the answer sounds like "could not": Two links could not be opened. The rest is in the report.']
    code, line = post.job(agent.replace("'x'", "'y'"), FILE + '[answer]\nfail_phrases = ["links could not"]\n').run()
    assert (code, line["reason"]) == (1, 'the answer says "links could not"')


def test_without_conditions_the_phrase_decides(post):
    assert post.job(f"print({reply('권한이 없어 파일을 쓰지 못했습니다.')!r})").run()[1]["reason"].startswith('the answer sounds like "permission denied"')
    assert (
        post.job(f"print({reply('All good.')!r})").run()[1]["reason"]
        == "nothing in the answer speaks against it, but the job has no [[file]] or [[command]] that would prove the work"
    )
    assert post.job("pass").run()[1]["reason"] == "the agent gave no answer"


def test_error_flag_and_exit_code(post):
    assert post.job(WRITES + "sys.exit(3)", FILE).run()[1]["reason"] == "the agent ended with exit code 3: Done."
    agent = f"open('report.md', 'w').write('x')\nprint({reply('broken', is_error=True)!r})"
    assert post.job(agent, FILE).run()[1]["reason"] == "the agent reported an error: broken"


def test_command_and_unchanged(post):
    keep = post.work / "keep"
    keep.mkdir()
    (keep / "a.txt").write_text("1", encoding="utf-8")
    (keep / "b.txt").write_text("1", encoding="utf-8")
    agent = f"open('keep/a.txt', 'w').write('2')\nos.remove('keep/b.txt')\nopen('keep/c.txt', 'w').write('3')\nprint({reply()!r})"
    check = f'[[command]]\nrun = [{json.dumps(sys.executable)}, "-c", "import sys; print(\'two rows missing\'); sys.exit(4)"]\n'
    code, line = post.job(agent, check, top='unchanged = ["keep"]').run()
    assert code == 1
    assert "ended with exit code 4: two rows missing" in line["reason"]
    assert "must not change, but keep/a.txt was changed, keep/b.txt was removed, keep/c.txt was added" in line["reason"]


def test_a_misspelled_unchanged_path_is_named(post):
    _, line = post.job(f"print({reply()!r})", top='unchanged = ["sorce"]').run()
    assert line["notes"] == ["unchanged names sorce, which did not exist before the run"]


def test_touching_without_changing_is_no_change(post):
    (post.work / "a.txt").write_text("1", encoding="utf-8")
    code, _ = post.job(f"os.utime('a.txt', (1, 1))\nprint({reply()!r})", top='unchanged = ["a.txt"]').run()
    assert code == 0


@pytest.mark.parametrize(
    "rule, content, reason",
    [
        ('format = "csv"\nrows = 3', "a,b\n1,2\n3,4\n", "has 2 rows, needs at least 3"),
        ('format = "csv"\nrows = 2', "a,b\n1,2\n3,4\n", None),
        ('format = "csv"', "a,b\n1,2\n3\n", "is not valid CSV: line 3 has 1 field, the header has 2"),
        ('format = "json"\nrows = 2', "[1]", "has 1 row, needs at least 2"),
        ('format = "json"', "{broken", "is not valid JSON"),
        ('contains = "^# "', "no title", "does not hold the pattern ^# "),
        ('lacks = "TODO"', "TODO later", "holds the pattern TODO, which it must not"),
        ("larger_than = 5", "12345", "has 5 bytes, must have more than 5"),
    ],
)
def test_file_rules(post, rule, content, reason):
    code, line = post.job(f"open('out.txt', 'w', newline='').write({content!r})\nprint({reply()!r})", f'[[file]]\npath = "out.*"\n{rule}\n').run()
    assert code == (1 if reason else 0)
    assert line["reason"].startswith("out.txt " + reason if reason else "all conditions met")


def test_rows_with_a_line_break_inside_a_field():
    assert count_rows('a,b\n"one\ntwo",2\n\n3,4\n', "csv") == 2
    assert count_rows('{"a":1}\n\n{"a":2}\n', "jsonl") == 2


def test_date_in_the_path_is_the_day_the_run_started(post):
    today = datetime.now().strftime("%Y-%m-%d")
    assert post.job(f"open('{today}.md', 'w').write('x')\nprint({reply()!r})", '[[file]]\npath = "{date}.md"\n').run()[0] == 0


# limits


def test_cost_limit(post):
    _, line = post.job(WRITES, FILE, limits="cost_usd = 0.01").run()
    assert line["reason"] == "it cost $0.02, the limit is $0.01"
    _, line = post.job("open('report.md', 'w').write('x')\nprint('fine')", FILE, limits="cost_usd = 1").run()
    assert line["reason"].startswith("there is a cost limit, but the output names no cost")


STUBBORN = """
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = "import signal, time, os; signal.signal(signal.SIGTERM, signal.SIG_IGN); open('pid%d' % {n}, 'w').write(str(os.getpid())); time.sleep(120)"
subprocess.Popen([sys.executable, '-c', child.replace('{n}', '1')])
subprocess.Popen([sys.executable, '-c', child.replace('{n}', '2')], start_new_session=True)
while not (os.path.exists('pid1') and os.path.exists('pid2')): time.sleep(0.02)
"""


def pids(post):
    return [int((post.work / n).read_text()) for n in ("pid1", "pid2")]


@posix_only
def test_the_time_limit_ends_children_that_ignore_signals_and_left_the_group(post, monkeypatch):
    monkeypatch.setattr("bulchimbeon.proc.PATIENCE", 0.3)
    post.job(STUBBORN + "time.sleep(120)")
    path = post.store.jobs / "night.toml"
    path.write_text(path.read_text().replace("minutes = 1", "minutes = 0.05"))
    code, line = post.run()
    assert code == 1
    assert line["reason"] == "time limit of 3 s reached; ended the agent and 2 processes it had started"
    assert [alive(p) for p in pids(post)] == [False, False]


@posix_only
def test_children_left_behind_after_a_good_end_are_ended(post, monkeypatch):
    monkeypatch.setattr("bulchimbeon.proc.PATIENCE", 0.3)
    code, line = post.job(STUBBORN + f"time.sleep(1.5)\nprint({reply()!r})").run()
    assert code == 0
    assert line["notes"] == ["ended 2 processes the agent had left running"]
    assert [alive(p) for p in pids(post)] == [False, False]


@posix_only
def test_without_ps_the_group_is_still_ended(post, monkeypatch):
    monkeypatch.setattr("bulchimbeon.proc.process_list", dict)
    code, line = post.job(f"print({reply()!r})").run()
    assert (code, line["notes"]) == (0, [])
    post.job("open('pid', 'w').write(str(os.getpid()))\ntime.sleep(120)")
    path = post.store.jobs / "night.toml"
    path.write_text(path.read_text().replace("minutes = 1", "minutes = 0.02"))
    assert post.run()[1]["reason"] == "time limit of 1 s reached; ended the agent and 0 processes it had started"
    assert not alive(int((post.work / "pid").read_text()))


def test_the_cost_a_user_sees(post, capsys):
    post.job(f"print({reply(total_cost_usd=0.0042)!r})").run()
    assert ", $0.0042, 1 try" in capsys.readouterr().out
    assert [say_cost(c) for c in (None, 0, 0.004, 0.02, 1.5)] == ["cost unknown", "$0.00", "$0.0040", "$0.02", "$1.50"]


def test_100_mb_of_output(post):
    agent = f"b = b'x' * 999_999 + b'\\n'\nfor _ in range(100): sys.stdout.buffer.write(b)\nsys.stdout.buffer.flush()\nprint({reply('The end.')!r})"
    code, line = post.job(agent, '[answer]\nmust_contain = ["The end."]\n').run()
    assert (code, line["cost_usd"]) == (0, 0.02)
    assert Path(line["transcript"]).stat().st_size > 100_000_000
    Path(line["transcript"]).unlink()


def test_too_much_output_is_stopped(post):
    _, line = post.job("while True: sys.stdout.buffer.write(b'y' * 100_000)", limits="output_mb = 1").run()
    assert line["reason"].startswith("more than 1 MB of output; ended the agent")
    Path(line["transcript"]).unlink()


# lock, kill, interruption

SLOW = f"open('started', 'a').write('x')\ntime.sleep(2)\nprint({reply()!r})"
WAITS = f"open('started', 'a').write('x')\nwhile not os.path.exists('go'): time.sleep(0.02)\nprint({reply()!r})"


def test_two_starts_in_the_same_second(post):
    post.job(WAITS)
    both = [post.start(), post.start()]
    try:
        assert wait_for(lambda: any(p.poll() is not None for p in both), 40)  # the one that found the lock taken
    finally:
        (post.work / "go").touch()
    codes = sorted(p.wait(40) for p in both)
    for p in both:
        p.communicate()
    assert codes == [0, 3]
    assert (post.work / "started").read_text() == "x"
    assert sorted(r["result"] for r in post.store.records()) == ["ok", "skipped"]


@posix_only
def test_killed_in_the_middle_then_the_next_run_cleans_up(post, monkeypatch):
    monkeypatch.setattr("bulchimbeon.proc.PATIENCE", 0.3)
    post.job(STUBBORN + "time.sleep(120)")
    first = post.start()
    running = post.store.running("night")
    assert wait_for(lambda: running.exists() and len(json.loads(running.read_text())["processes"]) >= 3, 20)
    first.kill()
    first.communicate()
    left = pids(post)
    assert [alive(p) for p in left] == [True, True]
    assert status_rows(post.store, time.time())[0]["result"] == "interrupted"
    code, _ = post.job(f"print({reply()!r})").run()
    assert code == 0
    assert [r["result"] for r in post.store.records()] == ["interrupted", "ok"]
    assert post.store.records()[0]["reason"] == "bulchimbeon itself was killed during this run; ended 3 processes still running"
    assert [alive(p) for p in left] == [False, False]


@posix_only
def test_a_stop_signal_ends_the_agent_and_is_logged(post):
    post.job(f"open('pid', 'w').write(str(os.getpid()))\ntime.sleep(120)\nprint({reply()!r})")
    first = post.start()
    assert wait_for(lambda: (post.work / "pid").exists() and (post.work / "pid").read_text())
    first.send_signal(signal.SIGTERM)
    assert first.wait(30) == 1
    first.communicate()
    line = post.store.records()[-1]
    assert (line["result"], line["reason"]) == ("interrupted", "stopped by SIGTERM")
    assert not alive(int((post.work / "pid").read_text()))


@posix_only
def test_nohup_keeps_working(post):
    post.job(SLOW)
    old = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        first = post.start()
    finally:
        signal.signal(signal.SIGHUP, old)
    assert wait_for(lambda: (post.work / "started").exists())
    first.send_signal(signal.SIGHUP)
    assert first.wait(30) == 0
    first.communicate()


def test_a_left_lock_file_does_not_block(post):
    (post.home / "locks").mkdir()
    (post.home / "locks" / "night.lock").write_text("99999")
    (post.home / "locks" / "night.running.json").write_text("half a fi")
    assert post.job(f"print({reply()!r})").run()[0] == 0


# repeats

REFUSED = {"is_error": True, "total_cost_usd": 0, "num_turns": 1, "usage": {"output_tokens": 0}}


def failing_first(text, **more):
    count = "n = len(os.listdir('tries')) if os.path.isdir('tries') else 0\nos.makedirs('tries', exist_ok=True)\nopen(f'tries/{n}', 'w').close()\n"
    return count + f"print({reply(text, **more)!r} if n == 0 else {reply()!r})"


def test_a_network_failure_before_any_work_is_repeated(post):
    code, line = post.job(failing_first("API Error: Connection error.", **REFUSED), "[repeat]\ntimes = 2\nwait_seconds = 0.1\n").run()
    assert (code, line["tries"], line["cost_usd"]) == (0, 2, 0.02)


def test_no_repeat_once_the_agent_may_have_acted_unless_safe(post):
    agent = failing_first("API Error: Connection error.", is_error=True)
    code, line = post.job(agent, "[repeat]\ntimes = 2\nwait_seconds = 0.1\n").run()
    assert (code, line["tries"]) == (1, 1)
    assert line["notes"] == ["not repeated after a network failure: the agent may already have done something, and safe is not set"]
    (post.work / "tries" / "0").unlink()
    code, line = post.job(agent, "[repeat]\ntimes = 2\nwait_seconds = 0.1\nsafe = true\n").run()
    assert (code, line["tries"], line["cost_usd"]) == (0, 2, 0.04)


def test_other_failures_are_never_repeated(post):
    code, line = post.job(failing_first("The table is empty.", **REFUSED), "[repeat]\ntimes = 5\nsafe = true\n").run()
    assert (code, line["tries"]) == (1, 1)


def test_the_reset_time_of_a_usage_limit_is_waited_for(post, monkeypatch):
    waited = []
    monkeypatch.setattr("bulchimbeon.runner.sleep_until", lambda moment: waited.append(moment - time.time()))
    text = f"Claude AI usage limit reached|{int(time.time()) + 600}"
    code, line = post.job(failing_first(text, **REFUSED), "[repeat]\ntimes = 1\n").run()
    assert (code, line["tries"]) == (0, 2)
    assert 620 < waited[0] < 632
    (post.work / "tries" / "0").unlink()
    (post.work / "tries" / "1").unlink()
    code, line = post.job(failing_first(text, **REFUSED), "[repeat]\ntimes = 1\nmax_wait_minutes = 5\n").run()
    assert (code, line["tries"]) == (1, 1)
    assert line["notes"][0].endswith("longer than max_wait_minutes")


def test_reset_times():
    noon = 1798599600.0  # 2026-12-30 12:00 in Seoul, 03:00 UTC
    assert reset_time("Claude AI usage limit reached|1798610400", noon) == 1798610400
    if POSIX:
        assert reset_time("You've hit your limit, resets 3pm (Asia/Seoul)", noon) == noon + 3 * 3600
        assert reset_time("resets 9:30am (Asia/Seoul)", noon) == noon + 21.5 * 3600
        assert reset_time("resets Jan 2 at 12pm (Asia/Seoul)", noon) == noon + 3 * 86400
    assert reset_time("resets 3 (UTC)", noon) is None
    assert reset_time("resets 13pm (UTC)", noon) is None
    assert reset_time("resets 3pm (Nowhere/Town)", noon) is None
    assert reset_time("come back later", noon) is None


# the answer


@pytest.mark.parametrize(
    "text, name",
    [
        ("Please run /login first.", "login needed"),
        ("로그인이 필요합니다", "login needed"),
        ("I don\u2019t have permission to write there.", "permission denied"),
        ("You've hit your limit", "usage limit reached"),
        ("사용량 한도에 도달했습니다", "usage limit reached"),
        ("The command was blocked before it ran.", "permission denied"),
        ("I was unable to finish.", "could not"),
        ("파일을 찾을 수 없었습니다", "could not"),
        ("The report is written and holds 12 rows.", None),
        ("보고서를 저장했습니다", None),
    ],
)
def test_default_phrases(text, name):
    hit = default_phrase(text)
    assert (hit and hit[0]) == name


def test_kinds_of_failure():
    assert failure_kind("API Error: 529 overloaded") == "network"
    assert failure_kind("You've hit your limit") == "usage limit"
    assert failure_kind("wrong password") is None


def test_answers_in_other_shapes(tmp_path):
    path = tmp_path / "out"
    path.write_text(json.dumps([{"type": "system"}, json.loads(reply("in a list"))]), encoding="utf-8")
    assert read_answer(path).text == "in a list"
    path.write_text('{"type": "system"}\n' + reply("last line", permission_denials=[{}, {}]) + "\n", encoding="utf-8")
    assert (read_answer(path).text, read_answer(path).refused) == ("last line", 2)
    path.write_text("plain words\n", encoding="utf-8")
    assert (read_answer(path).text, read_answer(path).cost) == ("plain words", None)
    path.write_text(reply(total_cost_usd="3"), encoding="utf-8")
    assert read_answer(path).cost is None


# schedule, status, notices


def at(*parts):
    return datetime(*parts).timestamp()


def test_missed_runs():
    hourly, daily = Schedule(every=3600), Schedule(at=[(7, 0)])
    assert missed(hourly, at(2026, 12, 30, 10), at(2026, 12, 30, 14, 2)) == 3
    assert missed(hourly, at(2026, 12, 30, 10), at(2026, 12, 30, 11)) == 0
    assert missed(daily, at(2026, 12, 27, 7, 0, 5), at(2026, 12, 30, 7, 0, 3)) == 2
    assert missed(daily, at(2026, 12, 29, 6, 59, 58), at(2026, 12, 30, 6, 59, 58)) == 0
    assert missed(daily, at(2026, 12, 31), at(2026, 12, 30)) == 0
    weekdays = Schedule(at=[(7, 0)], days=[0, 1, 2, 3, 4])
    assert missed(weekdays, at(2027, 1, 1, 7), at(2027, 1, 4, 7)) == 0  # Friday to Monday
    assert next_due(weekdays, at(2027, 1, 1, 7)) == at(2027, 1, 4, 7)
    assert [say_length(s) for s in (59, 61, 3600, 9000, 200000)] == ["59 s", "1 min 1 s", "1 h", "2 h 30 min", "2 days"]


def test_missed_runs_in_the_log_and_overdue_in_status(post, capsys):
    post.job(f"print({reply()!r})", '[schedule]\nevery = "1h"\n')
    old = time.time() - 4 * 3600
    post.store.append({"job": "night", "epoch": old, "result": "ok", "reason": "all conditions met"})
    assert main(["--home", str(post.home), "status"]) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["JOB", "LAST", "RUN", "RESULT", "LAST", "GOOD", "OVERDUE"]
    assert out[1].endswith("3 h")
    _, line = post.run()
    assert (line["missed"], line["notes"]) == (3, ["3 earlier runs were missed"])
    assert main(["--home", str(post.home), "status"]) == 0


def test_a_clock_that_went_back(post):
    post.job(f"print({reply()!r})", '[schedule]\nevery = "1h"\n')
    post.store.append({"job": "night", "epoch": time.time() + 7200, "result": "ok"})
    assert status_rows(post.store, time.time())[0]["reason"] == "the last good run lies in the future: did the clock change?"
    code, line = post.run()
    assert (code, line["notes"]) == (0, ["the clock is behind the last run"])


def test_notice_only_on_failure_and_recovery(post):
    told = post.work / "told"
    told.mkdir()
    tell = f"import os, sys; d = {str(told)!r}; open(os.path.join(d, str(len(os.listdir(d)))), 'wb').write(sys.stdin.buffer.read())"
    notice = f'[notice]\ncommand = [{json.dumps(sys.executable)}, "-c", {json.dumps(tell)}]\n'
    good, bad = f"print({reply()!r})", f"print({reply('Permission denied; $(touch hacked)')!r})"
    for agent in (good, good, bad, good, good):
        post.job(agent, notice).run()
    messages = [p.read_text(encoding="utf-8").splitlines()[0] for p in sorted(told.iterdir())]
    assert messages == [
        'night failed: the answer sounds like "permission denied": Permission denied; $(touch hacked)',
        "night recovered: nothing in the answer speaks against it, but the job has no [[file]] or [[command]] that would prove the work",
    ]


def test_a_broken_job_file_is_logged_not_only_printed(post):
    post.job("pass", "[limit]\nminutes = 3\n")
    code, line = post.run()
    assert (code, line["reason"]) == (1, "job file: the job file does not know: limit")


def test_the_log_survives_a_cut_line(post):
    post.home.joinpath("runs.jsonl").write_bytes(b'{"job": "night", "epo')
    post.store.append({"job": "night", "epoch": 1, "result": "ok"})
    assert [r["epoch"] for r in post.store.records()] == [1]


# job files, check, new, entry


@pytest.mark.parametrize(
    "text, message",
    [
        ('[agent]\nprompt = "x"\n[[file]]\npath = "a"\nlargerthan = 3', "[[file]] number 1 does not know: largerthan"),
        ('[agent]\nprompt = "x"\n[[file]]\npath = "a"\nrows = 3', "[[file]] number 1 rows needs a format"),
        ('[agent]\nprompt = "x"\n[[file]]\npath = "a"\ncontains = "("', "is not a valid regular expression"),
        ('[agent]\nprompt = "x"\n[schedule]\nat = ["25:00"]', "must hold times such as"),
        ('[agent]\nprompt = "x"\ncommand = "claude -p"', "[agent] command must be a command such as"),
        ("[agent]\n", "needs either prompt or prompt_file"),
        ('[agent]\nprompt = "x"\n[limits]\nminutes = true', "[limits] minutes must be a number"),
    ],
)
def test_wrong_job_files(tmp_path, text, message):
    path = tmp_path / "a.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(JobError, match=re.escape(message)):
        read_job(path)


def test_new_writes_a_valid_example_and_never_overwrites(post, capsys):
    assert main(["--home", str(post.home), "new", "daily"]) == 0
    path = post.store.jobs / "daily.toml"
    assert read_job(path).files[0].larger_than == 200
    path.write_text("mine")
    assert main(["--home", str(post.home), "new", "daily"]) == 2
    assert path.read_text() == "mine"
    assert "exists already" in capsys.readouterr().err


def test_every_line_that_is_off_in_the_example_works_when_on(tmp_path):
    text = EXAMPLE.replace('\nprompt = "Read', '\n# prompt = "Read')
    (tmp_path / "prompt.txt").write_text("hello", encoding="utf-8")
    lines = [re.sub(r"^# (?=[a-z_]+ = |\[)", "", line) for line in text.splitlines() if not line.startswith(("# prompt = ", "# every"))]
    path = tmp_path / "a.toml"
    path.write_text("\n".join(lines), encoding="utf-8")
    job = read_job(path)
    assert (job.prompt, job.files[0].rows, job.unchanged, job.notice[0], job.schedule.at) == ("hello", 10, ["src", "settings.json"], "mail", [(7, 0)])


def test_check_does_not_start_the_agent(post, capsys):
    post.job("open('started', 'w')", FILE)
    assert main(["--home", str(post.home), "check", "night"]) == 1
    out = capsys.readouterr().out
    assert "no   report.md does not exist" in out
    assert "night: the job file is valid. 2 of 3 hold now." in out
    assert not (post.work / "started").exists()


def test_entries(post, capsys):
    post.job("pass", '[schedule]\nat = ["07:30"]\ndays = ["mon", "sun"]\n')
    for kind, words in {"cron": "30 7 * * 1,0 PATH=", "launchd": "<key>Weekday</key>", "systemd": "OnCalendar=Mon,Sun *-*-* 07:30:00\nPersistent=true"}.items():
        assert main(["--home", str(post.home), "entry", kind, "night"]) == 0
        out = capsys.readouterr().out
        assert words in out
        assert "-P" in out
    post.job("pass", '[schedule]\nevery = "7m"\n')
    assert main(["--home", str(post.home), "entry", "cron", "night"]) == 2


def test_a_planted_module_in_the_working_folder_is_not_imported(post):
    post.job(f"print({reply()!r})")
    (post.work / "json.py").write_text("open('hacked', 'w')")
    command = [sys.executable, "-P", "-m", "bulchimbeon", "--home", str(post.home), "status"]
    subprocess.run(command, cwd=post.work, capture_output=True, timeout=30)
    assert not (post.work / "hacked").exists()


# found in the independent review


def test_an_empty_file_is_no_work(post):
    code, line = post.job(f"open('report.md', 'w').close()\nprint({reply()!r})", FILE).run()
    assert (code, line["reason"]) == (1, "report.md is empty")


def test_the_right_name_in_the_wrong_folder(post):
    agent = f"os.makedirs('sub')\nopen('sub/report.md', 'w').write('x')\nprint({reply()!r})"
    code, line = post.job(agent, FILE).run()
    assert (code, line["reason"]) == (1, "report.md does not exist")


def test_a_command_that_held_before_the_run_does_not_excuse_the_answer(post):
    (post.work / "report.md").write_text("from yesterday", encoding="utf-8")
    check = f'[[command]]\nrun = [{json.dumps(sys.executable)}, "-c", "open(\'report.md\')"]\n'
    agent = f"print({reply('I could not log in to the server.')!r})"
    code, line = post.job(agent, check).run()
    assert (code, line["reason"]) == (1, 'the answer sounds like "login needed": I could not log in to the server.')


def test_what_a_check_command_writes_is_not_blamed_on_the_agent(post):
    (post.work / "src").mkdir()
    (post.work / "src" / "a.py").write_text("x = 1", encoding="utf-8")
    check = f'[[command]]\nrun = [{json.dumps(sys.executable)}, "-c", "open(\'src/cache\', \'w\').close()"]\n'
    code, line = post.job(WRITES, FILE + check, top='unchanged = ["src"]').run()
    assert (code, line["reason"]) == (0, "all conditions met")


def test_csv_with_unusual_line_characters_inside_a_field():
    assert count_rows("a,b\n1,x\u2028y\n2,p\x0cq\n", "csv") == 2


def test_a_result_line_that_holds_u2028(tmp_path):
    path = tmp_path / "out"
    value = json.dumps(json.loads(reply("one\u2028two")), ensure_ascii=False)
    path.write_text('{"type": "system"}\n' + value + "\n", encoding="utf-8")
    assert (read_answer(path).text, read_answer(path).cost) == ("one\u2028two", 0.02)


def test_an_answer_cannot_break_the_log_or_show_a_secret(post):
    token = "sk-" + "ant-abcdefghijkl0123"
    text = f"I could not\r\n{{}}\u2028log\x1b[2J in with {token} today"
    _, line = post.job(f"print({reply(text)!r})", FILE).run()
    assert line["reason"] == 'report.md does not exist; the answer sounds like "could not": I could not {} log [2J in with [hidden] today'
    assert len(post.store.log.read_text(encoding="utf-8").splitlines()) == 1
    assert token not in post.store.log.read_text(encoding="utf-8")


def test_tidy():
    assert tidy("https://" + "me:pass1234@host/x") == "https://[hidden]@host/x"
    assert tidy("password=" + "abcd1234, next") == "[hidden], next"
    assert tidy("token: expired. The task-force-report is done") == "token: expired. The task-force-report is done"


def test_a_wrong_name_does_not_become_a_job(post, capsys):
    assert main(["--home", str(post.home), "run", "nihgt"]) == 2
    assert "no job file" in capsys.readouterr().err
    assert post.store.records() == []


def test_waiting_ends_although_the_clock_was_set_back(monkeypatch):
    real = time.time
    began = time.monotonic()
    moment = real() + 0.3
    calls = iter([real()])
    monkeypatch.setattr("bulchimbeon.runner.time.time", lambda: next(calls, real() - 86400))
    sleep_until(moment)
    assert 0.2 < time.monotonic() - began < 5


@posix_only
def test_a_reused_number_is_never_taken_for_ours(monkeypatch):
    now = {}
    monkeypatch.setattr("bulchimbeon.proc.process_list", lambda: now)
    now.update({900001: (1, 900001, "mon"), 900002: (900001, 900002, "mon"), 900003: (1, 900003, "sun")})
    tree = Tree({900001: ""}, {900001})
    tree.look()
    assert (tree.known, tree.groups) == ({900001: "mon", 900002: "mon"}, {900001, 900002})
    now.clear()  # 900001 has ended and a stranger has its number; the group of 900002 lives on without its leader
    now.update({900001: (1, 900001, "tue"), 900004: (900001, 900001, "tue"), 900005: (1, 900002, "tue")})
    tree.look()
    assert (tree.known, tree.groups) == ({900005: "tue"}, {900002})
    now.clear()  # now that group has ended as well and its number is a stranger's
    now.update({900002: (1, 900002, "wed")})
    tree.look()
    assert (tree.known, tree.groups) == ({}, set())


@posix_only
def test_the_mark_of_a_process_stays_the_same():
    first = process_list()[os.getpid()]
    time.sleep(1.1)
    assert process_list()[os.getpid()] == first


@posix_only
def test_a_left_record_with_reused_numbers_ends_nobody(post):
    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        record = {"job": "night", "epoch": time.time() - 60, "time": "", "result": "failed", "reason": ""}
        running = post.store.running("night")
        running.parent.mkdir(parents=True)
        running.write_text(json.dumps({"record": record, "processes": {str(stranger.pid): "Mon Jan  1 00:00:00 2024"}, "groups": [stranger.pid]}))
        assert post.job(f"print({reply()!r})").run()[0] == 0
        assert stranger.poll() is None
        assert post.store.records()[0]["reason"] == "bulchimbeon itself was killed during this run"
    finally:
        stranger.kill()
        stranger.wait()


@posix_only
def test_a_stop_signal_while_the_agent_is_being_ended(post):
    post.job(STUBBORN + "time.sleep(120)")
    path = post.store.jobs / "night.toml"
    path.write_text(path.read_text().replace("minutes = 1", "minutes = 0.05"))
    first = post.start()
    assert wait_for(lambda: (post.work / "pid2").exists() and (post.work / "pid2").read_text())
    time.sleep(4)  # the limit of 3 s has passed; the children ignore the polite signal for 5 s
    first.send_signal(signal.SIGTERM)
    assert first.wait(40) == 1
    first.communicate()
    assert post.store.records()[-1]["reason"] in ("stopped by SIGTERM", "time limit of 3 s reached; ended the agent and 2 processes it had started")
    assert [alive(p) for p in pids(post)] == [False, False]


@posix_only
def test_a_new_home_folder_is_closed_to_others(post):
    home = post.home.parent / "new home"
    assert main(["--home", str(home), "new", "a"]) == 0
    assert home.stat().st_mode & 0o077 == 0


def test_a_notice_without_a_command_is_refused(post):
    assert post.job("pass", "[notice]\n").run()[1]["reason"] == 'job file: [notice] needs command = ["program", "argument"]'


def test_entries_with_spaces_and_korean(tmp_path, capsys):
    home = tmp_path / "밤 작업 100%"
    (home / "jobs").mkdir(parents=True)
    (home / "jobs" / "불침번.toml").write_text('[agent]\nprompt = "x"\n[schedule]\nat = ["07:05"]\n', encoding="utf-8")
    wanted = [sys.executable, "-P", "-m", "bulchimbeon", "--home", str(home), "run", "불침번"]
    out = {}
    for kind in ("launchd", "cron", "systemd"):
        assert main(["--home", str(home), "entry", kind, "불침번"]) == 0
        out[kind] = capsys.readouterr().out
    plist = plistlib.loads(out["launchd"].encode("utf-8"))
    assert plist["ProgramArguments"] == wanted
    assert plist["StartCalendarInterval"] == [{"Hour": 7, "Minute": 5}]
    if shutil.which("plutil"):
        assert subprocess.run(["plutil", "-lint", "-"], input=out["launchd"].encode("utf-8"), capture_output=True).returncode == 0
    line = out["cron"].splitlines()[1]
    assert line.startswith("5 7 * * * PATH=")
    assert re.search(r"(?<!\\)%", line) is None
    assert shlex.split(line.replace("\\%", "%"))[6:-2] == wanted
    units = re.findall(r"^# ~/.config/systemd/user/(.+)$", out["systemd"], re.M)
    assert len(units) == 2 and all(re.fullmatch(r"bulchimbeon-[0-9a-f]{8}\.(service|timer)", u) for u in units)
    assert "100%%" in out["systemd"]


# old contents are no proof of new work

SORRY = "I could not reach the server, so I used what was there."


@pytest.mark.parametrize(
    "agent, path, source",
    [
        ("os.utime('2026-01-01.md', (1, 1))", "2026-01-01.md", "2026-01-01.md"),
        ("import shutil; shutil.copy('2026-01-01.md', time.strftime('%Y-%m-%d') + '.md')", "{date}.md", "2026-01-01.md"),
        ("import shutil; shutil.copy('2026-01-01.md', 'report.md')", "report.md", "2026-01-01.md"),
        ("os.replace('2026-01-01.md', 'report.md')", "report.md", "2026-01-01.md"),
    ],
)
def test_an_old_file_touched_copied_or_renamed_does_not_excuse_the_answer(post, agent, path, source):
    old = post.work / "2026-01-01.md"
    old.write_text("an old report", encoding="utf-8")
    rule = f'[[file]]\npath = "{path}"\n'
    code, line = post.job(f"{agent}\nprint({reply(SORRY)!r})", rule).run()
    assert (code, line["reason"]) == (1, f'the answer sounds like "could not": {SORRY}')
    written = Path(line["files"][0]).name
    assert line["notes"] == [f"{written} holds the same contents as {source} before the run, so it does not prove new work"]


def test_the_same_result_written_again_is_good_with_a_note(post):
    assert post.job(WRITES, FILE).run()[1]["notes"] == []
    code, line = post.run()
    assert (code, line["reason"]) == (0, "all conditions met")
    assert line["notes"] == ["report.md holds the same contents as report.md before the run, so it does not prove new work"]


def test_one_new_file_beside_a_copy_is_proof(post):
    (post.work / "a.md").write_text("old", encoding="utf-8")
    agent = f"open('b.md', 'w').write('old')\nopen('c.md', 'w').write('fresh')\nprint({reply(SORRY)!r})"
    code, line = post.job(agent, '[[file]]\npath = "*.md"\n').run()
    assert (code, line["notes"]) == (0, [f'the answer sounds like "could not": {SORRY}'])


@posix_only
def test_unchanged_sees_through_links(post):
    outside = post.home.parent / "outside"
    (outside / "sub").mkdir(parents=True)
    (outside / "a.csv").write_text("1", encoding="utf-8")
    (post.work / "a.csv").symlink_to(outside / "a.csv")
    (post.work / "data").symlink_to(outside)
    agent = f"open('a.csv', 'w').write('2')\nprint({reply()!r})"
    assert post.job(agent, top='unchanged = ["a.csv"]').run()[1]["reason"] == "must not change, but a.csv was changed"
    agent = f"open('data/new.csv', 'w').write('2')\nprint({reply()!r})"
    assert post.job(agent, top='unchanged = ["data"]').run()[1]["reason"] == "must not change, but data/new.csv was added"


def test_a_job_named_like_the_lock_of_the_log_does_not_wait_for_itself(post):
    start = time.monotonic()
    assert post.job(WRITES, FILE, name="_log").run("_log")[0] == 0
    assert time.monotonic() - start < 20
