"""The title of a pull request must say which branch it is for.

A pull request against a release branch (``release-0.5``) starts its title with that branch in brackets, then the Jira
reference: ``[release-0.5] OSAC-1234: what it does`` or ``[release-0.5] NO-ISSUE: what it does``. A pull request against
any other branch (``main``) has no such prefix. The prefix is how a person scanning a list of pull requests, or a
release manager, sees at once which release a change goes into, and it catches the common mistake of opening a
cherry-pick against the wrong branch.

Prow's jira plugin does not read a title that starts with a prefix, so a release pull request never gets the label
``jira/valid-reference``. For those the title is the only place the reference can be judged, which is why the verdict
says so (``reference_in_title``): the caller then checks the reference in the title instead of waiting for a label.

The rule is pure: strings in, a verdict out. Reading the pull request is the caller's job.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TITLE_MAX = 300  # a longer title is cut before it is matched, so the match stays cheap

RELEASE_BRANCH = re.compile(r"release-[0-9]+\.[0-9]+")
_REFERENCE = r"(?:NO-ISSUE|[A-Z][A-Z0-9]*-[0-9]+)"
_PREFIX = re.compile(r"\[(release-[0-9]+\.[0-9]+)\]")  # the marker alone: what follows it is judged apart
_REFERENCE_AFTER_PREFIX = re.compile(rf"\[release-[0-9]+\.[0-9]+\] {_REFERENCE}: ")


@dataclass(frozen=True)
class TitleVerdict:
    ok: bool
    why: str
    # The branch is a release branch: Prow cannot label the pull request, so the title decides the Jira reference.
    reference_in_title: bool = False


def is_release_branch(branch: str) -> bool:
    return RELEASE_BRANCH.fullmatch(branch) is not None


def check_title(base: str, title: str) -> TitleVerdict:
    """Judge the branch prefix of ``title`` for a pull request against ``base``."""
    title = title[:TITLE_MAX]
    prefix = _PREFIX.match(title)
    if not is_release_branch(base):
        if prefix is not None:
            return TitleVerdict(
                False,
                f"The title starts with [{prefix.group(1)}], but the pull request is against {base or 'no branch'}: "
                f"remove the prefix, or open the pull request against {prefix.group(1)}",
            )
        return TitleVerdict(True, "No branch prefix needed")
    expected = f"[{base}] "
    if prefix is not None and prefix.group(1) != base:
        return TitleVerdict(
            False,
            f"The title starts with [{prefix.group(1)}], but the pull request is against {base}: "
            f"start the title with {expected.strip()}",
            reference_in_title=True,
        )
    if prefix is None or not title.startswith(expected):  # also a marker with no space after it
        return TitleVerdict(
            False,
            f"A pull request against {base} starts its title with {expected.strip()}, "
            f"for example: {expected}OSAC-1234: what it does",
            reference_in_title=True,
        )
    if _REFERENCE_AFTER_PREFIX.match(title) is None:
        return TitleVerdict(
            False,
            f"No Jira reference after the prefix: start the title with {expected}OSAC-1234: or {expected}NO-ISSUE:",
            reference_in_title=True,
        )
    return TitleVerdict(True, "Valid branch prefix and reference", reference_in_title=True)
