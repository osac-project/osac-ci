import json
from pathlib import Path

import pytest

from osac_ci.policy import PolicyError, load_policy, parse_policy

pytestmark = pytest.mark.unit

MINIMAL = """
version: 1
repo: o/r
jobs:
  a: {check: A}
"""


def test_minimal_policy_gets_defaults() -> None:
    policy = parse_policy(MINIMAL)
    job = policy.jobs["a"]
    assert job.kind == "cheap" and job.required_at == ("pr", "queue")
    assert "lgtm" in policy.merge.required_labels


def test_toy_policy_is_valid_and_not_osac(toy_policy) -> None:  # type: ignore[no-untyped-def]
    assert toy_policy.repo == "example/toy"
    assert toy_policy.merge.required_labels == ("approved",)


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        (MINIMAL.replace("jobs:", "extra: 1\njobs:"), "extra"),
        (MINIMAL.replace("version: 1", "version: 2"), "version"),
        (MINIMAL.replace("a: {check: A}", "A_Bad: {check: A}"), "must match"),
        (MINIMAL.replace("a: {check: A}", "a: {check: A}\n  b: {check: A}"), "same check"),
        (MINIMAL.replace("{check: A}", "{check: A, needs_readiness: true}"), "kind: e2e"),
        (MINIMAL.replace("{check: A}", "{check: A, required_at: []}"), "at least one"),
        (MINIMAL.replace("{check: A}", "{check: A, required_at: [pr, pr]}"), "repeat"),
        (MINIMAL.replace("{check: A}", "{check: A, required_at: [merge]}"), "required_at"),
        (MINIMAL.replace("a: {check: A}", "{}"), "jobs"),
        (MINIMAL.replace("{check: A}", "{check: ''}"), "check"),
        (MINIMAL.replace("{check: A}", "{check: A, typo_field: 1}"), "typo_field"),
    ],
)
def test_invalid_policies_are_rejected_with_a_useful_message(text: str, fragment: str) -> None:
    with pytest.raises(PolicyError) as err:
        parse_policy(text)
    assert fragment in str(err.value)


def test_not_yaml_and_not_a_mapping() -> None:
    with pytest.raises(PolicyError, match="not valid YAML"):
        parse_policy("a: [unclosed")
    with pytest.raises(PolicyError, match="mapping"):
        parse_policy("- just\n- a list\n")


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(PolicyError, match="cannot read"):
        load_policy(tmp_path / "nope.yml")


# --- the Jira line: its own name, and a pattern that cannot hold a worker ---------------------------------------------


def jira_policy(jira: str, extra: str = "") -> str:
    return f"{MINIMAL}jira_reference: {{{jira}}}\n{extra}"


@pytest.mark.parametrize("name", ["CI Autopilot", "E2E", "A"])
def test_the_jira_line_may_not_take_the_name_of_another_line_of_the_service(name: str) -> None:
    """One check of the commit, and the Jira write runs last: a valid title could turn a failed gate green."""
    with pytest.raises(PolicyError, match="another check"):
        parse_policy(jira_policy(f"check: {name!r}"))


def test_the_jira_line_may_not_take_the_override_or_the_authorization_name() -> None:
    override = "override: {approvers: ['@a'], check_name: Waiver}\n"
    with pytest.raises(PolicyError, match="another check"):
        parse_policy(jira_policy("check: Waiver", override))
    with pytest.raises(PolicyError, match="another check"):
        parse_policy(jira_policy("check: OSAC CI authorization", "trust: {}\n"))


def test_a_name_of_its_own_and_the_default_are_fine() -> None:
    assert parse_policy(jira_policy("check: 'Title has a key'")).jira_reference.check == "Title has a key"  # type: ignore[union-attr]
    assert parse_policy(jira_policy("mode: title")).jira_reference.check == "Jira reference"  # type: ignore[union-attr]
    assert parse_policy(MINIMAL).jira_reference is None


def test_the_names_the_reconciler_writes_are_the_ones_the_policy_refuses() -> None:
    from osac_ci import policy
    from osac_ci.service import reconcile

    assert (reconcile.GATE, reconcile.E2E_SUM) == (policy.GATE_CHECK, policy.E2E_CHECK) == ("CI Autopilot", "E2E")


@pytest.mark.parametrize(
    "pattern", ["(a+)+", "(a*)*", r"(\w+\s?)*", "(x+x+)+y", "((ab)*c)+", "(?:[a-z]+)*:", "(a+){2,}"]
)
def test_a_pattern_that_repeats_a_repeat_without_a_bound_is_refused(pattern: str) -> None:
    with pytest.raises(PolicyError, match="already repeats"):
        parse_policy(jira_policy(f"mode: title, title_pattern: {json.dumps(pattern)}"))


@pytest.mark.parametrize(
    "pattern",
    [
        r"(NO-ISSUE|[A-Z][A-Z0-9]*-[0-9]+): ",
        "(foo|bar)+: ",
        r"[A-Z]+-\d+: ",
        r"(a{1,3}){1,3}b",
        "(?:OSAC|ACM)-[0-9]+: ",
        "x*y*z*",
    ],
)
def test_ordinary_patterns_and_bounded_repeats_pass(pattern: str) -> None:
    assert (
        parse_policy(jira_policy(f"mode: title, title_pattern: {json.dumps(pattern)}")).jira_reference.title_pattern
        == pattern
    )  # type: ignore[union-attr]


def test_a_pattern_that_is_not_a_regular_expression_is_still_refused_first() -> None:
    with pytest.raises(PolicyError, match="not a regular expression"):
        parse_policy(jira_policy("mode: title, title_pattern: '(['"))
