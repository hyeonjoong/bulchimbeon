# bulchimbeon

Wraps one unattended agent job and judges whether it really did its work.

An agent that runs from cron, launchd or a scheduler can answer "I could not log in", stop politely and end with exit code 0. To the scheduler that is a success. A study of LLM agents on two benchmarks found that among failed runs, 45 to 48% in two of the three tau2-bench domains and 3% in the third asserted success, and 75.8% among AppWorld coding-agent runs that gave an explicit status ([arXiv 2606.09863](https://arxiv.org/abs/2606.09863)). LLM judges detected it poorly there.

bulchimbeon (불침번, Korean for the night watch) asks no second model. A small TOML file says what must be true after the run, and the program looks.

```text
$ bulchimbeon run export
export: failed: sales.csv does not exist; the answer sounds like "could not": I couldn't complete the export. I only have file Read and Write tools
  12 s, $0.0016, 1 try
  transcript: ~/.bulchimbeon/transcripts/export/20261230-181955-39214-1.out
$ echo $?
1
```

That is a real run of Claude Haiku (job name and paths shortened). `claude -p` itself reported `"is_error": false, "subtype": "success"`.

[한국어 안내](https://github.com/hyeonjoong/bulchimbeon/blob/main/README.ko.md) | [Design notes (Korean)](https://github.com/hyeonjoong/bulchimbeon/blob/main/docs/planning.ko.md)

## Start

```bash
pip install git+https://github.com/hyeonjoong/bulchimbeon
```

```bash
bulchimbeon new export
```

This writes a commented example to `~/.bulchimbeon/jobs/export.toml`. Edit it, then:

```bash
bulchimbeon check export
```

```bash
bulchimbeon run export
```

`check` tests the job file and the conditions without starting the agent. When a run is good, print an entry for your scheduler. Nothing is installed for you:

```bash
bulchimbeon entry launchd export
```

`cron` and `systemd` work too. The entry needs a `[schedule]` in the job file.

## A job file

```toml
unchanged = ["src", "visitors.csv"]

[agent]
prompt = "Read visitors.csv and write ranking.csv, highest first."
folder = "/path/to/work"
command = ["claude", "-p", "--output-format", "json", "--allowedTools", "Read,Write"]

[limits]
minutes = 10
cost_usd = 0.5

[repeat]
times = 2

[[file]]
path = "ranking.csv"
format = "csv"
rows = 3

[[command]]
run = ["python3", "check_ranking.py"]

[schedule]
at = ["07:00"]

[notice]
command = ["mail", "-s", "night job", "me"]
```

| part | what it does |
|---|---|
| `[[file]]` | The file must exist, not be empty, and be written during this run, unless `new = false`. Also `larger_than` (bytes), `contains`, `lacks`, `format` (json, jsonl, csv) and `rows` (at least). `*` and `{date}` work in the path; with `*`, one file that meets the rule is enough |
| `[[command]]` | Runs after the agent and must end with exit code 0 |
| `unchanged` | Files and folders whose contents must be the same when the agent has ended. Above 16 MB, size and time are compared |
| `[answer]` | `fail_phrases` and `must_contain`, next to default phrases in English and Korean: login needed, permission denied, usage limit, could not |
| `[limits]` | Time, cost and size of the output |
| `[repeat]` | Repeats after a network failure or a usage limit, nothing else |
| `[notice]` | A command that gets the message on standard input, on failure and on recovery |

An unknown key is an error, so a typing mistake cannot switch a check off. Any agent that runs from a command line works. Cost, and repeats without `safe = true`, need the JSON output of `claude -p`.

## How it judges

- A default phrase such as "could not" is a failure when nothing proves the work. When a file under `[[file]]` was written in this run with contents that were not there before, and every file and command condition holds, it is only a note, because a good report may say that two links could not be opened. A `[[command]]` alone does not excuse the phrase, as it may have held before the run too. Your own `fail_phrases` always count.
- "New" means that the file differs in time, size or identity from before the run (after a repeat: from before the last try). The clock is not used, so a clock that jumps does not matter.
- If the contents of a new file are the same as before the run, the file was touched, copied, or written again with the same result. The program cannot tell which, so the run gets a note, and the file does not excuse a phrase such as "could not". The comparison covers the files the path matches, those for other dates, and files with the same ending in the same folder, up to 16 MB each and 256 MB together, newest first.
- A repeat happens only if the JSON shows that the model had not written a single token, so nothing can have been done. Set `safe = true` if running twice does no harm. After a usage limit it waits until the reset time in the message, up to `max_wait_minutes`. Without a readable reset time it does not repeat.
- The lock belongs to the operating system and goes away with its holder. If bulchimbeon itself is killed, the next run ends what the old one left running, logs it as interrupted, and goes on.
- At the time limit the agent and its descendants get a signal, and 5 seconds later one that cannot be ignored. Processes that the agent leaves behind after a normal end are ended too. Only processes that descend from the agent are ended, known by number and start time, never by name.

Each run adds one JSON line to `~/.bulchimbeon/runs.jsonl`: time, job, result, reason, cost, length, output files, transcript, and missed runs. Line ends and control characters in the agent's words become spaces, and common kinds of keys and tokens become `[hidden]`, there and in notices. `bulchimbeon status` shows all jobs:

```text
JOB      LAST RUN     RESULT  LAST GOOD    OVERDUE
export   12-30 18:20  failed  never
    sales.csv does not exist; the answer sounds like "could not": I couldn't complete the export.
ranking  12-30 18:20  ok      12-30 18:20
```

It exits with 1 if a job failed, is overdue or never ran, so another monitor can call it.

## What was tested

- The test suite uses fake agents: a killed run, a left lock file, two starts in the same second, a clock that went back, reused process numbers, children that ignore signals and leave the process group, 100 MB of output, and each condition with its message.
- With Claude Haiku: a job that cannot succeed (export from a server, with only Read and Write) was run 3 times. Each time the agent said so politely with `is_error: false`, and bulchimbeon reported a failure. A job that can succeed was run twice and was judged good both times.
- Claude Haiku waiting for a 97-second command under a limit of 24 seconds was ended together with the shell and the command. Without a connection (`ECONNREFUSED`), the run was repeated once after 1 second and then reported as failed.
- A real usage limit was not met during testing. Its messages, and changes of the clock, were tested with invented data only.
- This is a handful of short runs. It shows that the parts work together, and says nothing about how often real jobs fail in this way.

## Other tools

- [Healthchecks](https://healthchecks.io/docs/) notices pings that do not come, and failures that a script reports. It is a good partner: if the whole machine is off, only something outside can tell you. Its documentation does not mention looking at the output files of a job.
- [OpenCrons](https://pkg.go.dev/github.com/DikaVer/opencrons), [OpenRoutine](https://pypi.org/project/openroutine/) and [clauck](https://github.com/CoreyRDean/clauck) start agents on a schedule and keep logs. Their pages, as read on 2026-12-30, do not describe conditions on the outcome. Their source code was not read. bulchimbeon has no scheduler of its own.

## Limits

- It checks what you wrote down. A file with the right shape and invented contents passes. An old file that the agent only touched or copied passes with a note if the answer sounds fine. Use `[[command]]` for a real check. A command that already holds before the run proves nothing about the run; `bulchimbeon check` shows whether it does.
- The cost limit is read after the run. It fails the job and stops repeats, but cannot stop a run halfway. For that, add `--max-budget-usd` to the Claude command.
- A machine that is asleep cannot send a notice. Missed runs show up at the next run and in `status`.
- The time limit counts time awake on macOS and Linux.
- Descendants are found with `ps` every 3 seconds. A process that starts its own session and loses its parent between two looks can get away. On Windows `taskkill` is used, and left processes of a killed run are not cleaned up.
- If you edit a file under `unchanged` while the job runs, that counts as a change. Folders named `.git` are left out, and linked folders inside a named folder are not entered.
- A broken job file is logged and shown in `status`, but gives no notice, because the notice command is in that file.
- Transcripts are never deleted, and they hold whatever the agent printed, secrets included. A new home folder is readable only by you on macOS and Linux. Hiding keys in the log works by pattern and will miss some.
- A `[[command]]` that runs over its time is ended, but not what it started itself.
- A job whose file you delete stays in `status` until you remove its lines from `runs.jsonl`.
- The entries are checked as text. The launchd one also passed `plutil -lint`. They were not installed and run through launchd, cron or systemd. A job name that is not ASCII gets a short code as its systemd unit name.

## Development

```bash
pip install -e ".[test]"
```

```bash
pytest -n 2
```

No dependencies. MIT license.
