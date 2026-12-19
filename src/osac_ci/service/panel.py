"""The panel of the ``CI Autopilot`` check: what the gate is made of, as a table you read by clicking the check.

The service posts no comment (an app that may comment may approve), so the one place it can say more than a title is
the summary of a check. Everything in it comes from the look that wrote the check, and the text of GitHub (job names,
titles) is escaped, since a check summary is rendered as Markdown. It carries no time, so a look that finds nothing new
writes nothing.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

ROWS_MAX = 40  # suites and jobs shown: a panel is a summary, not a log
CELL_MAX = 120
_STATE = {
    "passed": "Passed", "failed": "Failed", "running": "Running", "pending": "Waiting", "none": "Not started",
    "success": "Passed", "failure": "Failed", "in_progress": "Running", "queued": "Queued", "skipped": "Skipped",
}  # fmt: skip
_UNSAFE = re.compile(r"[|<>`\[\]\r\n\t]")


def md(text: object, limit: int = CELL_MAX) -> str:
    """Text from GitHub as one safe table cell: no table break, no markup, no link, no line break, not too long."""
    clean = _UNSAFE.sub(" ", str(text)).replace("@", "@\u200b").strip()
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def word(state: str) -> str:
    return _STATE.get(state, md(state.replace("_", " ").capitalize(), 30))


def ci_detail(passed: int, failed: Sequence[str], running: Sequence[str]) -> str:
    parts = []
    if failed:
        parts.append(f"failed: {', '.join(failed)}")
    if running:
        parts.append(f"running: {', '.join(running)}")
    if passed:
        parts.append(f"{passed} passed")
    return md("; ".join(parts) or "no jobs yet")


def render(
    gate: str,
    gate_why: str,
    rows: Sequence[tuple[str, str, str]],
    sha: str,
    scope: str,
    number: int | None = None,
    run_url: str = "",
) -> str:
    """``rows`` are (stage, state, detail); a stage that starts with two spaces is shown under the one above it."""
    lines = [
        f"### CI Autopilot: {word(gate)}",
        "",
        md(gate_why, 300),
        "",
        "| Stage | State | Detail |",
        "|---|---|---|",
    ]
    for stage, state, detail in rows[:ROWS_MAX]:
        indent = "&nbsp;&nbsp;&nbsp;" if stage.startswith("  ") else ""
        lines.append(f"| {indent}{md(stage.strip(), 60)} | {word(state)} | {md(detail)} |")
    if len(rows) > ROWS_MAX:
        lines.append(f"| … | | {len(rows) - ROWS_MAX} more |")
    where = f"{scope} #{number}, " if number else ""
    link = f" · [E2E run]({run_url})" if re.fullmatch(r"https://github\.com/[\w./-]+", run_url) else ""
    note = "_Written by the Autopilot service from GitHub's own state; nothing here is typed by a person._"
    lines += ["", f"{where}commit `{sha[:12]}`{link}", "", note]
    return "\n".join(lines)
