"""Read what the agent printed: its answer, cost and error flag, and the phrases in it that mean failure."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

WHOLE = 16 * 1024 * 1024  # up to this size the output is read whole
TAIL = 2 * 1024 * 1024  # above it, only the end


@dataclass
class Answer:
    text: str = ""
    cost: float | None = None
    is_error: bool = False
    turns: int | None = None
    output_tokens: int | None = None
    refused: int = 0
    is_json: bool = False
    cut: bool = False

    @property
    def did_nothing(self) -> bool:
        """True only if the output proves that the model never wrote a word, so it cannot have used a tool."""
        return self.is_json and self.output_tokens == 0 and not self.cost and (self.turns or 0) <= 1


def read_tail(path: Path, whole: int = WHOLE, tail: int = TAIL) -> tuple[str, bool]:
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > whole:
                handle.seek(size - tail)
            return handle.read(whole).decode("utf-8", "replace"), size > whole
    except OSError:
        return "", False


def number(value: Any) -> float | None:
    good = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1e9
    return float(value) if good else None


def find_result(text: str) -> dict[str, Any] | None:
    """The result object of claude -p, from --output-format json, a JSON array, or stream-json lines."""

    def is_result(value: Any) -> bool:
        return isinstance(value, dict) and (value.get("type") == "result" or "total_cost_usd" in value)

    try:
        whole = json.loads(text)
    except (ValueError, RecursionError):
        whole = None
    if is_result(whole):
        return whole
    if isinstance(whole, list):
        return next((v for v in reversed(whole) if is_result(v)), None)
    for line in reversed(text.split("\n")):  # splitlines would also split at U+2028, which JSON may hold as it is
        if line.startswith("{") and '"result"' in line:
            try:
                value = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if is_result(value):
                return value
    return None


def read_answer(path: Path) -> Answer:
    text, cut = read_tail(path)
    found = find_result(text)
    if found is None:
        return Answer(text=text.strip(), cut=cut)
    result = found.get("result")
    if not isinstance(result, str):
        errors = found.get("errors")
        result = "; ".join(map(str, errors)) if isinstance(errors, list) else ""
    usage = found.get("usage") if isinstance(found.get("usage"), dict) else {}
    turns, tokens = number(found.get("num_turns")), number(usage.get("output_tokens"))
    refused = found.get("permission_denials")
    subtype = found.get("subtype")
    return Answer(
        text=result.strip(),
        cost=number(found.get("total_cost_usd")),
        is_error=bool(found.get("is_error")) or (isinstance(subtype, str) and subtype.startswith("error")),
        turns=None if turns is None else int(turns),
        output_tokens=None if tokens is None else int(tokens),
        refused=len(refused) if isinstance(refused, list) else 0,
        is_json=True,
        cut=cut,
    )


# Every pattern is a plain list of alternatives without open-ended repeats, so its time grows with the text and no faster.
PHRASES = {
    "login needed": re.compile(
        r"not logged in|please (?:log|sign) in|run /login|invalid api key|session (?:has )?expired|token (?:has )?expired"
        r"|(?:login|log in|sign-in|sign in|authentication) (?:is |was |has )?(?:needed|required|expired|failed)"
        r"|(?:could not|couldn't|cannot|can't|unable to) (?:log|sign) in"
        r"|로그인이? ?(?:필요|해야|실패|만료|되어 있지|돼 있지|할 수 없|하지 못)|인증이? ?(?:필요|실패|만료)",
        re.I,
    ),
    "permission denied": re.compile(
        r"permission (?:was |is )?(?:denied|required|needed)|access (?:was |is )?denied|(?:don't|do not) have (?:the )?(?:permission|access)"
        r"|needs? your (?:permission|approval)|grant (?:me )?(?:permission|access)|(?:was|were|is|are) blocked"
        r"|권한이? ?(?:없|필요|거부)|승인이? ?필요|허용해 ?주",
        re.I,
    ),
    "usage limit reached": re.compile(
        r"(?:usage|session|weekly|rate|5-hour|spending) limit|(?:hit|reached) your limit|credit balance is too low|사용량? ?한도|한도에 도달|한도를 초과", re.I
    ),
    "could not": re.compile(
        r"\b(?:could not|couldn't|cannot|can't|can not|unable to|not able to|failed to)\b|수 없(?:었|습|어|다|네)|(?:하지|지) 못했|실패했|실패하였", re.I
    ),
}
LIMIT = re.compile(r"(?:usage|session|weekly|5-hour|opus|sonnet) limit|(?:hit|reached) your limit|limit reached", re.I)
NETWORK = re.compile(
    r"ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENOTFOUND|EAI_AGAIN|ENETUNREACH|socket hang up|fetch failed|connection (?:error|refused|reset|timed out|closed)"
    r"|network (?:error|is unreachable)|could not resolve host|overloaded|service unavailable|API Error: 5[0-9][0-9]",
    re.I,
)


def plain(text: str) -> str:
    return text.replace("\u2019", "'").replace("\u00a0", " ")


SECRET = re.compile(
    r"\b(?:sk-|gh[opsur]_|github_pat_|xox[a-z]-|AKIA|AIza|hf_|glpat-|eyJ)[A-Za-z0-9_.-]{8,}|\bBearer [A-Za-z0-9_.+/=-]{8,}"
    r"|(?<=://)[^\s/:@]{1,100}:[^\s/@]{1,100}(?=@)|\b(?:password|passwd|secret|token|api[_-]?key)[=:] ?(?=[^\s,;]{0,60}[0-9])[^\s,;]{4,}",
    re.I,
)
CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]+")


def tidy(text: str) -> str:
    """One line for the log, the terminal and the notice: no line ends, no control characters, no well-known kinds of secrets."""
    return SECRET.sub("[hidden]", CONTROL.sub(" ", text))


def around(text: str, start: int, end: int) -> str:
    """The words around a hit, on one line, for a person to judge."""
    begin = max(0, start - 40)
    if begin:  # do not start in the middle of a word
        space = text.find(" ", begin, start)
        begin = space if space >= 0 else start
    return " ".join(text[begin : end + 60].split())[:140]


def default_phrase(text: str) -> tuple[str, str] | None:
    text = plain(text)
    for name, pattern in PHRASES.items():
        match = pattern.search(text)
        if match:
            return name, around(text, *match.span())
    return None


def own_phrase(text: str, phrases: list[str]) -> str | None:
    low = plain(text).casefold()
    return next((p for p in phrases if plain(p).casefold() in low), None)


def failure_kind(text: str) -> str | None:
    text = plain(text)
    if LIMIT.search(text):
        return "usage limit"
    return "network" if NETWORK.search(text) else None


MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
EPOCH = re.compile(r"limit reached\|([0-9]{10})\b")
RESET = re.compile(
    r"resets? (?:at )?(?:([a-z]{3})[a-z]{0,6} ([0-9]{1,2}),? (?:at )?)?([0-9]{1,2})(?::([0-9]{2}))? ?(am|pm)?\b"
    r"(?: ?\(([A-Za-z_]{1,30}(?:/[A-Za-z_]{1,30}){0,2})\))?",
    re.I,
)


def reset_time(text: str, now: float) -> float | None:
    """When the usage limit resets, as seconds since 1970, or None if the text does not say it clearly."""
    text = plain(text)
    match = EPOCH.search(text)
    if match:
        return float(match[1])
    match = RESET.search(text)
    if not match:
        return None
    month, day, hour, minute, half, zone = match.groups()
    hour, minute = int(hour), int(minute or 0)
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half.lower() == "pm" else 0)
    elif match[4] is None:
        return None  # "resets 3" is not a time
    try:
        here = datetime.fromtimestamp(now, ZoneInfo(zone)) if zone else datetime.fromtimestamp(now).astimezone()
        when = here.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if month:
            when = when.replace(month=MONTHS.index(month.lower()) + 1, day=int(day))
            if when < here - timedelta(days=180):
                when = when.replace(year=when.year + 1)
        elif when <= here:
            when += timedelta(days=1)
        return when.timestamp()
    except (ValueError, KeyError, OSError):  # an unknown zone, or 31 February
        return None
