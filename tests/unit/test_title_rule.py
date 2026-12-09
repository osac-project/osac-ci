"""The branch prefix of a pull request title: [release-X.Y] for a release branch, none for any other."""

from __future__ import annotations

import json

import pytest

from osac_ci import cli
from osac_ci.title_rule import TITLE_MAX, check_title, is_release_branch

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "base, title",
    [
        ("release-0.5", "[release-0.5] OSAC-1234: fix the thing"),
        ("release-0.5", "[release-0.5] NO-ISSUE: fix the thing"),
        ("release-12.30", "[release-12.30] ISSUE-12345: PR Title"),
        ("release-0.5", "[release-0.5] A1-9: key with a digit"),
    ],
)
def test_a_release_pull_request_with_its_prefix_and_a_reference_passes(base: str, title: str) -> None:
    verdict = check_title(base, title)
    assert verdict.ok, verdict.why
    assert verdict.reference_in_title


@pytest.mark.parametrize(
    "base, title",
    [
        ("main", "OSAC-1234: fix the thing"),
        ("main", "NO-ISSUE: fix the thing"),
        ("main", "fix the thing"),  # the reference is the Jira line's business, not the prefix rule's
        ("main", "Fix [release-0.5] in the middle"),
        ("feature-x", "OSAC-1: a branch that is not a release branch"),
        ("release-0.5-hotfix", "OSAC-1: not a release branch name"),
    ],
)
def test_a_pull_request_against_another_branch_needs_no_prefix(base: str, title: str) -> None:
    verdict = check_title(base, title)
    assert verdict.ok, verdict.why
    assert not verdict.reference_in_title


@pytest.mark.parametrize(
    "base, title, said",
    [
        ("release-0.5", "OSAC-1234: fix", "starts its title with [release-0.5]"),  # no prefix
        ("release-0.5", "fix", "starts its title with [release-0.5]"),
        ("release-0.5", "[release-0.4] OSAC-1234: fix", "starts with [release-0.4], but the pull request is against"),
        ("release-0.5", "[release-0.5] fix the thing", "No Jira reference after the prefix"),
        ("release-0.5", "[release-0.5] OSAC-1234 fix", "No Jira reference after the prefix"),  # no colon
        ("release-0.5", "[release-0.5] osac-1234: fix", "No Jira reference after the prefix"),  # lower case key
        ("release-0.5", "[release-0.5]OSAC-1234: fix", "starts its title with [release-0.5]"),  # no space
        ("release-0.5", "[Release-0.5] OSAC-1234: fix", "starts its title with [release-0.5]"),
        ("release-0.5", " [release-0.5] OSAC-1234: fix", "starts its title with [release-0.5]"),  # leading space
        ("release-0.5", "[release-0.5] [release-0.5] fix", "No Jira reference after the prefix"),
        ("release-0.5", "", "starts its title with [release-0.5]"),
    ],
)
def test_a_release_pull_request_that_breaks_the_rule_says_what_to_write(base: str, title: str, said: str) -> None:
    verdict = check_title(base, title)
    assert not verdict.ok
    assert said in verdict.why
    assert verdict.reference_in_title


@pytest.mark.parametrize("title", ["[release-0.5]OSAC-1: fix", "[release-0.5]", "[release-0.5]  OSAC-1: fix"])
def test_a_prefix_on_another_branch_fails_whatever_follows_it(title: str) -> None:
    verdict = check_title("main", title)
    assert not verdict.ok
    assert "remove the prefix" in verdict.why


def test_a_prefix_on_a_pull_request_against_main_fails_and_names_both_ways_out() -> None:
    verdict = check_title("main", "[release-0.5] OSAC-1234: fix")
    assert not verdict.ok
    assert "remove the prefix" in verdict.why
    assert "release-0.5" in verdict.why
    assert not verdict.reference_in_title


def test_only_the_start_of_a_very_long_title_is_read() -> None:
    padding = "x" * TITLE_MAX
    assert check_title("release-0.5", f"[release-0.5] OSAC-1: {padding}").ok
    # A reference pushed past the cut is not seen, so a title that hides it behind padding fails.
    assert not check_title("release-0.5", f"[release-0.5] {padding} OSAC-1: fix").ok


@pytest.mark.parametrize(
    "branch, expected",
    [
        ("release-0.5", True),
        ("release-10.2", True),
        ("release-0", False),
        ("release-0.5.1", False),
        ("main", False),
        ("xrelease-0.5", False),
        ("release-0.5\n", False),
        ("", False),
    ],
)
def test_which_branches_are_release_branches(branch: str, expected: bool) -> None:
    assert is_release_branch(branch) is expected


def test_the_command_prints_the_verdict_as_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["check-title", "--base", "release-0.5", "--title", "[release-0.5] NO-ISSUE: x"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ok": True,
        "why": "Valid branch prefix and reference",
        "reference_in_title": True,
    }
    assert cli.main(["check-title", "--base", "main", "--title=[release-0.5] NO-ISSUE: x"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["reference_in_title"] is False
