"""Print, never install, the lines for cron, launchd and systemd."""

from __future__ import annotations

import hashlib
import os
import plistlib
import shlex
import shutil
import sys

from .job import DAYS, Job, JobError
from .store import Store


def command_of(store: Store, job: Job) -> list[str]:
    # -P: do not import Python files that happen to lie in the working folder
    named = job.name if store.job_path(job.name) == job.path else str(job.path)
    return [sys.executable, "-P", "-m", "bulchimbeon", "--home", str(store.home), "run", named]


def search_path(job: Job) -> str:
    """Schedulers start with a short PATH. Add the folder of the agent program and the usual ones."""
    program = shutil.which(job.command[0])
    folders = ([os.path.dirname(os.path.abspath(program))] if program else []) + ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]
    return ":".join(dict.fromkeys(folders))


def need_schedule(job: Job) -> None:
    if not job.schedule:
        raise JobError("the job has no [schedule], so there is no entry to print")


def cron(store: Store, job: Job) -> str:
    need_schedule(job)
    plan = job.schedule
    if plan.every:
        minutes = plan.every // 60
        if minutes < 60 and 60 % minutes == 0:
            times = [f"*/{minutes} * * * *" if minutes > 1 else "* * * * *"]
        elif minutes % 60 == 0 and minutes < 1440 and 24 % (minutes // 60) == 0:
            times = [f"0 */{minutes // 60} * * *" if minutes > 60 else "0 * * * *"]
        else:
            raise JobError('cron cannot express this "every" evenly; use at = ["07:00"], or launchd or systemd')
    else:
        days = "*" if len(plan.days) == 7 else ",".join(str((d + 1) % 7) for d in plan.days)
        times = [f"{minute} {hour} * * {days}" for hour, minute in plan.at]
    # In a crontab a percent sign means a new line unless it is escaped.
    line = f"PATH={shlex.quote(search_path(job))} {shlex.join(command_of(store, job))} >/dev/null 2>&1".replace("%", "\\%")
    return "# Add with: crontab -e. cron does not make up for runs missed while the machine slept.\n" + "".join(f"{t} {line}\n" for t in times)


def launchd(store: Store, job: Job) -> str:
    need_schedule(job)
    plan = job.schedule
    data = {
        "Label": f"bulchimbeon.{job.name}",
        "ProgramArguments": command_of(store, job),
        "EnvironmentVariables": {"PATH": search_path(job)},
        "ExitTimeOut": 30,
    }
    if plan.every:
        data["StartInterval"] = plan.every
    else:
        times = [{"Hour": h, "Minute": m} for h, m in plan.at]
        data["StartCalendarInterval"] = times if len(plan.days) == 7 else [{**t, "Weekday": (d + 1) % 7} for d in plan.days for t in times]
    return plistlib.dumps(data, sort_keys=False).decode("utf-8")


def systemd(store: Store, job: Job) -> str:
    need_schedule(job)
    plan = job.schedule

    def quote(text: str) -> str:
        text = text.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        return f'"{text}"'

    if plan.every:
        when = f"OnActiveSec={plan.every}\nOnUnitActiveSec={plan.every}\n"
    else:
        days = "" if len(plan.days) == 7 else ",".join(DAYS[d].capitalize() for d in plan.days) + " "
        when = "".join(f"OnCalendar={days}*-*-* {h:02}:{m:02}:00\n" for h, m in plan.at) + "Persistent=true\n"
    # Names of units may hold ASCII only, so a Korean job name is replaced by a short code.
    unit = f"bulchimbeon-{job.name if job.name.isascii() else hashlib.sha256(job.name.encode()).hexdigest()[:8]}"
    return (
        f"# ~/.config/systemd/user/{unit}.service\n[Unit]\nDescription=bulchimbeon {job.name}\n\n[Service]\nType=oneshot\n"
        f"Environment={quote('PATH=' + search_path(job))}\nExecStart={' '.join(quote(a).replace('$', '$$') for a in command_of(store, job))}\n\n"
        f"# ~/.config/systemd/user/{unit}.timer\n[Unit]\nDescription=bulchimbeon {job.name}\n\n[Timer]\n{when}\n[Install]\nWantedBy=timers.target\n\n"
        f"# then: systemctl --user enable --now {unit}.timer\n"
    )


KINDS = {"cron": cron, "launchd": launchd, "systemd": systemd}
