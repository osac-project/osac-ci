"""The panel of the gate check: a table, with the text of GitHub made safe to put in it."""

from __future__ import annotations

import pytest

from osac_ci.service import panel

pytestmark = pytest.mark.unit
SHA = "a" * 40


def test_text_from_github_is_one_plain_cell() -> None:
    cell = panel.md("a | b\nc `d` <e> [f](g)")
    assert not any(ch in cell for ch in "|<>`[]\n"), cell
    assert panel.md("@octocat and @org/team").count("@\u200b") == 2, "a mention that does not mention"
    assert panel.md("x" * 500) == "x" * 119 + "…"
    assert panel.md("  padded  ") == "padded"


def test_a_state_is_a_word_a_person_reads() -> None:
    assert [panel.word(s) for s in ("passed", "failed", "running", "pending", "none", "in_progress", "success")] == [
        "Passed", "Failed", "Running", "Waiting", "Not started", "Running", "Passed",
    ]  # fmt: skip
    assert panel.word("timed_out") == "Timed out" and panel.word("x|y") == "X y"


def test_the_ci_detail_names_what_failed_what_runs_and_how_many_passed() -> None:
    assert panel.ci_detail(3, (), ()) == "3 passed"
    assert panel.ci_detail(1, ("unit",), ("e2e", "lint")) == "failed: unit; running: e2e, lint; 1 passed"
    assert panel.ci_detail(0, (), ()) == "no jobs yet"


def test_the_panel_has_the_gate_the_rows_the_commit_and_no_time() -> None:
    rows = [
        ("CI", "passed", "3 passed"),
        ("E2E", "running", "running: alpha"),
        ("  Alpha", "in_progress", "In progress"),
    ]
    text = panel.render(
        "pending", "waiting for E2E", rows, SHA, "pull request", 12, "https://github.com/o/r/actions/runs/9"
    )
    assert text.splitlines()[:3] == ["### CI Autopilot: Waiting", "", "waiting for E2E"]
    assert "| CI | Passed | 3 passed |" in text and "| E2E | Running | running: alpha |" in text
    assert "| &nbsp;&nbsp;&nbsp;Alpha | Running | In progress |" in text
    assert f"pull request #12, commit `{'a' * 12}` · [E2E run](https://github.com/o/r/actions/runs/9)" in text
    assert text == panel.render(
        "pending", "waiting for E2E", rows, SHA, "pull request", 12, "https://github.com/o/r/actions/runs/9"
    )


@pytest.mark.parametrize(
    "url", ["http://evil.example/x", "https://evil.example/x", "javascript:alert(1)", "https://github.com/a b"]
)
def test_only_a_github_link_is_linked(url: str) -> None:
    assert "[E2E run]" not in panel.render("passed", "", [], SHA, "pull request", 1, url)


def test_a_long_list_is_cut_and_says_how_many_more() -> None:
    rows = [(f"suite-{i}", "passed", "") for i in range(panel.ROWS_MAX + 5)]
    text = panel.render("passed", "ok", rows, SHA, "pull request", 1)
    assert text.count("| Passed |") == panel.ROWS_MAX and "| … | | 5 more |" in text and len(text) < 65_535


def test_text_in_the_rows_cannot_break_the_table() -> None:
    text = panel.render("failed", "bad | <b>", [("a|b", "failed", "x\n| y |")], SHA, "pull request", 1)
    assert "<b>" not in text
    assert all(line.count("|") in (0, 4) for line in text.splitlines() if line.startswith("| a"))
