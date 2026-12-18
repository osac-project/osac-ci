"""The comment that says why a pull request was taken out of the merge queue because it conflicts with an entry ahead of
it, and how to read it back.

The comment is the record: GitHub's own timeline only says the pull request was removed ("manual"), not why. The control
comment's status block is rewritten from GitHub's state every time, so it finds this comment again (by its marker, which
names the head commit it is about) to keep saying why. A new commit changes the head, so the notice then no longer
applies and the block goes back to what GitHub says.

Pure: strings and dataclasses, no GitHub access (``queue_conflict.py`` posts the comment).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

MARKER_START = "<!-- osac-ci:queue-conflict:"
_MARKER = re.compile(r"<!-- osac-ci:queue-conflict:(?P<sha>[0-9a-f]{40}) -->")
_WITH = re.compile(r"<!-- with:(?P<numbers>[0-9, ]*) -->")
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
FILES_SHOWN = 10
SPACE = re.compile(r"[\x00-\x1f`|<>\[\]]")


@dataclass(frozen=True)
class Notice:
    sha: str  # the head commit that was taken out of the queue
    with_prs: tuple[int, ...]  # the pull requests ahead of it that it conflicts with
    url: str = ""  # where the comment is
    at: str = ""  # when it was posted (always before the removal it explains)


def marker(sha: str) -> str:
    return f"{MARKER_START}{sha} -->"


def _file(name: str) -> str:
    """A path from the repository as text safe inside backticks of a comment: no backtick, no markup, no line break."""
    return SPACE.sub("?", name)[:200]


def _refs(numbers: Sequence[int]) -> str:
    return ", ".join(f"#{n}" for n in numbers)


def comment_text(
    sha: str,
    author: str,
    with_prs: Sequence[int],
    shared: Mapping[int, Sequence[str]],
    files: Sequence[str],
    base: str,
    auto_merge_off: bool,
    total_files: int = 0,
) -> str:
    """The new comment: who is told, what conflicts with what, and what to do. ``shared`` is the files each pull request
    ahead also changed among the conflicting ``files``."""
    who = f"@{author} " if LOGIN.fullmatch(author) else ""
    ahead = _refs(with_prs) if with_prs else "the pull requests ahead of it"
    lines = [
        marker(sha),
        f"<!-- with:{','.join(str(n) for n in with_prs)} -->",
        f"{who}This pull request was taken out of the merge queue: it does not merge with {ahead}, "
        f"which {'is' if len(with_prs) == 1 else 'are'} ahead of it in the queue, "
        f"although it merges cleanly into `{base}` today.",
        "",
    ]
    if files:
        lines.append("Conflicting files:")
        for name in files[:FILES_SHOWN]:
            others = [n for n in with_prs if name in shared.get(n, ())]
            lines.append(f"- `{_file(name)}`" + (f" (also changed by {_refs(others)})" if others else ""))
        if max(total_files, len(files)) > FILES_SHOWN:
            lines.append(f"- and {max(total_files, len(files)) - FILES_SHOWN} more")
        lines.append("")
    lines.append(
        f"To fix it: wait for {ahead} to merge (or be taken out), rebase on `{base}`, resolve the conflict and push. "
        "The merge queue takes the pull request again when it is queued again."
        + (
            " Auto-merge was turned off so that it does not go straight back in; it turns on again by itself once "
            "the new commit is approved."
            if auto_merge_off
            else " Auto-merge is still on and could not be turned off: it may put the pull request back in the queue, "
            "so turn it off until the conflict is fixed."
        )
    )
    return "\n".join(lines)


def not_removed_text(author: str, with_prs: Sequence[int], base: str) -> str:
    """What the comment says when the removal failed after it was posted and it could not be deleted. It has no marker:
    it is not a notice of a removal, and nothing reads it as one."""
    who = f"@{author} " if LOGIN.fullmatch(author) else ""
    ahead = _refs(with_prs) if with_prs else "the pull requests ahead of it"
    return (
        f"{who}A merge conflict with {ahead} was found when this pull request was queued, but taking it out of the "
        f"merge queue failed, so it is still queued. GitHub will remove it itself; "
        f"rebase on `{base}` to fix the conflict."
    )


def read_notice(comments: Iterable[Mapping[str, object]], sha: str, bot: str) -> Notice | None:
    """The newest notice of the app for this head commit, or None. Only the app's own comment counts: a comment of
    anyone else with the marker says nothing."""
    found: Notice | None = None
    for comment in comments:
        user = comment.get("user")
        login = str(user.get("login", "")) if isinstance(user, Mapping) else ""
        body = str(comment.get("body", ""))
        hit = _MARKER.search(body)
        if login != bot or hit is None or hit["sha"] != sha:
            continue
        numbers = _WITH.search(body)
        with_prs = tuple(int(n) for n in re.findall(r"[0-9]+", numbers["numbers"])) if numbers else ()
        found = Notice(sha, with_prs, str(comment.get("html_url") or ""), str(comment.get("created_at") or ""))
    return found


def row_text(notice: Notice, base: str = "") -> str:
    """The sentence of the status block's merge queue row, after "removed from the queue:"."""
    ahead = _refs(notice.with_prs) if notice.with_prs else "the pull requests ahead of it"
    return (
        f"it conflicts with {ahead}, which {'is' if len(notice.with_prs) == 1 else 'are'} "
        f"ahead of it; rebase{f' on {base}' if base else ''} and queue it again"
    )
