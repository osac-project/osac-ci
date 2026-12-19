"""Commands in pull request comments: ``@ci-autopilot <command>``, answered in a comment of the service.

A person in the review thread can ask what the service knows without opening the panel, the checks and the history:
``help``, ``status`` (why the pull request is not merging), ``flake [job]`` (does a failed job look like a flake) and
``retest [job]`` (run the failed jobs of the CI run again).

The rules, so that a comment can never become a way to do what the service may not:

* A command is a fixed word. What follows it is only text to match a job name against: it is never run, never put in a
  request and never repeated unescaped.
* Only an organization member (``OWNER``, ``MEMBER``) is answered; anyone else, a bot and the service's own comments
  get nothing, not even a refusal (a reply to a stranger is a way to be made to post).
* The comment is read again from GitHub when the command is carried out, so what the webhook said is only a hint, and a
  comment that was edited or deleted meanwhile is judged as it is now.
* Each comment is answered once (it is recorded in the history, so a restart does not answer it again), and a pull
  request gets only a few answers in a short time.
* ``retest`` is the one command that writes: it re-runs failed jobs of the CI run of the head commit, a few times for
  each commit, and not in a repository the service only watches. It never starts anything else.

This module is the words and the rules; ``server.py`` reads GitHub and posts the answer.
"""

from __future__ import annotations

import re
import threading
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from osac_ci.service.panel import md

HANDLE = "@ci-autopilot"
# The command is the whole first word after the handle (up to a space), so `retest2` is a word of its own and not
# `retest` with the argument `2`; what follows the space is the argument.
_LINE = re.compile(r"^\s*@ci-autopilot(?![\w-])[ \t]*(?P<word>\S*)[ \t]*(?P<args>.*)$", re.IGNORECASE)
WORDS = {"help": "help", "status": "status", "why": "status", "flake": "flake", "retest": "retest"}
NAMES = ("help", "status", "flake", "retest", "unknown")  # what the numbers are counted by
RESULTS = ("answered", "ignored", "failed")
MEMBERS = frozenset({"OWNER", "MEMBER"})
ARGS_MAX = 120
LINES_READ = 30  # the command is in the first lines of a comment
RETESTS_PER_COMMIT = 2
JOBS_PER_RETEST = 10
ANSWERS_PER_PULL_REQUEST = 6  # in ANSWER_WINDOW seconds
ANSWER_WINDOW = 600.0
_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(frozen=True)
class Command:
    name: str  # help | status | flake | retest | unknown
    args: str = ""  # what followed the word: text to match a job against, and nothing else
    word: str = ""  # what was typed, for "I do not know ..."


def parse(body: str) -> Command | None:
    """The command of a comment, or None when it has none. Only a line that starts with the handle counts (a quote of
    an earlier answer starts with ``>``, a mention in a sentence does not start the line)."""
    for line in body.splitlines()[:LINES_READ]:
        found = _LINE.match(line)
        if found is None:
            continue
        word = found["word"].lower()
        args = _CONTROL.sub(" ", found["args"]).strip()[:ARGS_MAX]
        if not word:
            return Command("help")
        name = WORDS.get(word)
        return Command(name, args, word) if name else Command("unknown", "", _CONTROL.sub("", word)[:30])
    return None


def refusal(comment: Mapping[str, object], bot: str) -> str:
    """Why a comment is not answered, or "" when it is. Nothing is said to the person: the reason is for the log."""
    user = comment.get("user")
    if not isinstance(user, Mapping) or not user.get("login"):
        return "the comment has no author"
    login = str(user["login"])
    if str(user.get("type")) == "Bot" or login.endswith("[bot]") or login == bot:
        return "a bot"
    if str(comment.get("author_association")) not in MEMBERS:
        return "not an organization member"
    return ""


class Limiter:
    """A few answers for each pull request in a short time: a loop of commands (or a person holding a key down) is
    ignored after that, not answered."""

    def __init__(self, count: int = ANSWERS_PER_PULL_REQUEST, window: float = ANSWER_WINDOW) -> None:
        self._count, self._window = count, window
        self._lock = threading.Lock()
        self._seen: dict[tuple[str, int], deque[float]] = {}

    def allow(self, repo: str, number: int, now: float) -> bool:
        with self._lock:
            seen = self._seen.setdefault((repo, number), deque())
            while seen and seen[0] <= now - self._window:
                seen.popleft()
            if len(seen) >= self._count:
                return False
            seen.append(now)
            return True


# --- the words -------------------------------------------------------------------------------------------------------


def login_of(comment: Mapping[str, object]) -> str:
    user = comment.get("user")
    login = str(user.get("login", "")) if isinstance(user, Mapping) else ""
    return login if _LOGIN.fullmatch(login) else ""


def answer(comment_id: int, login: str, text: str, command: Command) -> str:
    """The comment that answers: the marker (which says whose comment it answers), who is told, the answer, and how to
    ask again. It never starts a line with the handle, so it cannot be taken for a command."""
    who = f"@{login} " if login else ""
    head = f"<!-- autopilot:answer:{comment_id} -->\n{who}{text}"
    if command.name in ("help", "unknown"):
        return head  # the answer is the list: no line to say how to ask for it
    typed = f"{HANDLE} {command.word}".strip() if command.word else HANDLE
    asked = f"`{typed.replace('`', '')}`"
    return f"{head}\n\n<sub>Answer to {asked}. Other commands: ``{HANDLE} help``.</sub>"


HELP = f"""The commands (an organization member writes one at the start of a line of a comment):

| Command | What it does |
|---|---|
| `{HANDLE} status` (or `why`) | Why this pull request is not merging: the gate, the checks, the E2E. |
| `{HANDLE} flake [job]` | Whether a failed job looks like a flake, from the history of that job elsewhere. |
| `{HANDLE} retest [job]` | Runs the failed CI jobs again (twice for each commit; E2E suites: `/test`). |
| `{HANDLE} help` | This list. |

Autopilot reads GitHub and the history; it never approves, merges or changes a file."""


def unknown(word: str) -> str:
    return f"I do not know `{md(word, 30)}`. {HELP}"


def status(summary: str, closed: str = "") -> str:
    if closed:
        return f"This pull request is {closed}: there is nothing left to wait for."
    return summary.strip() or "There is no gate to show for this pull request yet."


def no_failed_job(args: str) -> str:
    what = f" matching `{md(args, 60)}`" if args else ""
    return f"No job{what} has failed on the latest commit, so there is nothing to judge."


def retest(
    started: Sequence[str], refused: Sequence[tuple[str, str]], left: int, unconfirmed: Sequence[str] = ()
) -> str:
    """The answer to a retest: the jobs started, the ones GitHub refused or that were not tried, and the one whose
    request got no answer (it may have started: it is said so, and it was not asked for again)."""
    lines: list[str] = []
    if started:
        lines.append(f"Running again: {', '.join(f'`{md(n, 60)}`' for n in started)}.")
    for name in unconfirmed:
        lines.append(f"- `{md(name, 60)}`: no answer from GitHub, so it may be running again. Look at the run.")
    for name, why in refused:
        lines.append(f"- `{md(name, 60)}` was not run again: {md(why, 120)}.")
    if not lines:
        lines.append("Nothing was run again.")
    lines.append(f"{left} more re-run{'s' if left != 1 else ''} of this commit allowed.")
    return "\n".join(lines)


def retest_refused(why: str) -> str:
    return f"I did not run anything again: {why}."


def jobs_matching(names: Iterable[str], args: str) -> list[str]:
    """The names of the jobs a command is about: all of them, or the ones whose name has ``args`` in it."""
    wanted = args.lower()
    return [n for n in dict.fromkeys(names) if not wanted or wanted in n.lower()]
