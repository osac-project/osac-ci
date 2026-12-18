"""The words and the rules of the queue conflict check that need no git and no GitHub: the comment and its notice,
the row of the status block, and the walk over the entries ahead against a git that answers from a table."""

from __future__ import annotations

from typing import Any

from osac_ci import manual_run
from osac_ci import queue_conflict as qc
from osac_ci.github.api import Response
from osac_ci.queue_notice import Notice, comment_text, marker, read_notice, row_text

BOT = "osac-ci[bot]"


HEAD = "c" * 40


class Together:
    """A git where the pull request conflicts only with both entries ahead together, never with either alone."""

    def merge_tree(self, ours: str, theirs: str) -> qc.Merged:
        both = ours == "base+t1+t2" and theirs == "mine"
        return qc.Merged(f"t:{theirs}", ("f.txt",) if both else ())

    def squash(self, parent: str, tree: str) -> str:
        return f"{parent}+{tree.removeprefix('t:')}"

    def changed(self, base: str, head: str) -> frozenset[str]:
        return frozenset({"f.txt"}) if head == "t1" else frozenset({"g.txt"})


def test_a_conflict_that_only_the_entries_together_cause_is_told_by_the_files_they_changed() -> None:
    found = qc.find_conflict(Together(), "base", [(1, "t1"), (2, "t2")], "mine")  # type: ignore[arg-type]
    assert found is not None and found.with_prs == (1,) and found.shared == {1: ("f.txt",)}


def test_the_comment_says_who_what_and_how_to_fix_it() -> None:
    text = comment_text(HEAD, "dev", (5, 9), {5: ("f.txt",), 9: ("f.txt", "g.txt")}, ("f.txt", "g.txt"), "main", True)
    assert text.startswith(marker(HEAD)) and "@dev" in text
    assert "with #5, #9" in text and "which are ahead" in text
    assert "- `f.txt` (also changed by #5, #9)" in text and "- `g.txt` (also changed by #9)" in text
    assert "rebase on `main`" in text and "Auto-merge was turned off" in text


def test_a_bot_author_is_not_mentioned_and_a_file_name_cannot_break_the_comment() -> None:
    text = comment_text(HEAD, "dependabot[bot]", (5,), {}, ("a`b\n| c <x>.txt",), "main", True)
    assert "@dependabot" not in text and "`a?b?? c ?x?.txt`" in text


def test_a_long_list_of_files_is_cut() -> None:
    names = tuple(f"f{i}.txt" for i in range(15))
    text = comment_text(HEAD, "dev", (5,), {5: names}, names, "main", True)
    assert text.count("- `f") == 10 and "- and 5 more" in text


def test_the_notice_is_read_back_only_from_the_app_and_only_for_the_head_it_is_about() -> None:
    mine = comment_text(HEAD, "dev", (5, 9), {}, ("f.txt",), "main", True)

    def comment(login: str, body: str, url: str = "https://x/1") -> dict[str, Any]:
        return {"user": {"login": login}, "body": body, "html_url": url}

    comments = [comment("someone", mine, "https://x/fake"), comment(BOT, "hello"), comment(BOT, mine, "https://x/real")]
    notice = read_notice(comments, HEAD, BOT)
    assert notice == Notice(HEAD, (5, 9), "https://x/real")
    assert read_notice(comments, "d" * 40, BOT) is None, "a new commit: the notice is about the old one"
    assert read_notice([comment("someone", mine)], HEAD, BOT) is None


def test_the_row_of_the_status_block_names_the_entries_ahead() -> None:
    assert "conflicts with #5, which is ahead" in row_text(Notice(HEAD, (5,)), "main")
    assert "the pull requests ahead of it" in row_text(Notice(HEAD, ()))


class Comments:
    def __init__(self, comments: list[dict[str, Any]] | None = None, status: int = 200) -> None:
        self.comments, self.status = comments or [], status

    def request(self, method: str, path: str, *, params: Any = None, body: Any = None) -> Response:
        assert path == "/repos/o/r/issues/7/comments"
        return Response(self.status, self.comments if self.status == 200 else {}, {})


def pull(head: str = HEAD) -> dict[str, Any]:
    return {"head": {"sha": head}, "base": {"ref": "main"}}


def noticed(head: str = HEAD) -> dict[str, Any]:
    body = comment_text(head, "dev", (5,), {}, ("f.txt",), "main", True)
    return {
        "user": {"login": BOT},
        "body": body,
        "html_url": "https://github.com/o/r/pull/7#issuecomment-1",
        "created_at": "2026-12-18T01:18:09Z",
    }


APP_REMOVAL = {"at": "2026-12-18T01:18:10Z", "by": "osac-ci"}  # a second after the notice, by the app


GITHUBS_WORD = manual_run.QueueView("removed", "taken out by a person", True, **APP_REMOVAL)


def row_for(client: Any, head: str = HEAD, queue: manual_run.QueueView = GITHUBS_WORD) -> manual_run.QueueView:
    return manual_run._with_conflict_notice(client, "o/r", 7, pull(head), queue, BOT)  # noqa: SLF001


def test_the_queue_row_says_why_the_app_took_the_pull_request_out_and_links_the_comment() -> None:
    view = row_for(Comments([noticed()]))
    assert view.state == "removed" and not view.by_person
    assert view.detail == "it conflicts with #5, which is ahead of it; rebase on main and queue it again"
    assert view.url == "https://github.com/o/r/pull/7#issuecomment-1"
    row = manual_run.status_block(HEAD, manual_run.PrStatus("waiting", queue=view))
    assert any("**Merge queue:** removed from the queue: [it conflicts with \\#5" in line for line in row), row


def test_a_new_commit_puts_the_row_back_to_what_github_says() -> None:
    assert row_for(Comments([noticed("a" * 40)]), head="b" * 40) == GITHUBS_WORD


def test_a_comment_that_cannot_be_read_leaves_the_row_as_it_was() -> None:
    assert row_for(Comments(status=500)) == GITHUBS_WORD
    assert row_for(Comments([])) == GITHUBS_WORD


class Scripted:
    """A git that answers each merge from a table: ``failed`` is the set of (ours, theirs) that conflict by exit status
    alone (no file named, as a directory rename can); everything else merges."""

    def __init__(self, failed: set[tuple[str, str]]) -> None:
        self.failed, self.merges, self.squashes = failed, [], []  # type: ignore[var-annotated]

    def merge_tree(self, ours: str, theirs: str) -> qc.Merged:
        self.merges.append((ours, theirs))
        return qc.Merged(f"t:{theirs}", (), failed=(ours, theirs) in self.failed)

    def squash(self, parent: str, tree: str) -> str:
        self.squashes.append((parent, tree))
        return f"{parent}+{tree.removeprefix('t:')}"

    def changed(self, base: str, head: str) -> frozenset[str]:
        return frozenset()


def test_a_conflict_that_names_no_file_is_still_a_conflict_and_still_names_the_entry() -> None:
    git = Scripted({("base+t1", "mine")})
    found = qc.find_conflict(git, "base", [(1, "t1")], "mine")  # type: ignore[arg-type]
    assert found is not None and found.files == () and found.with_prs == (1,)
    assert found.shared == {1: ()}, "the entry that conflicts with it by itself, though no file is named"


def test_an_entry_ahead_that_conflicts_by_status_alone_is_skipped_not_applied() -> None:
    git = Scripted({("base", "t1")})
    assert qc.find_conflict(git, "base", [(1, "t1")], "mine") is None  # type: ignore[arg-type]
    assert git.squashes == [], "the entry that does not merge was not applied"
    assert git.merges == [("base", "t1"), ("base", "mine")]


def test_an_entry_that_merges_after_the_one_before_but_not_with_the_base_alone_is_not_blamed() -> None:
    """t2 merges on top of t1 but conflicts with the base by status only: it is applied, but not named as the cause."""
    git = Scripted({("base+t1+t2", "mine"), ("base+t1", "mine"), ("base", "t2")})
    found = qc.find_conflict(git, "base", [(1, "t1"), (2, "t2")], "mine")  # type: ignore[arg-type]
    assert found is not None and found.with_prs == (1,) and found.shared == {1: ()}
    assert ("base+t2", "mine") not in git.merges, "the entry that conflicts with the base alone is skipped"


def test_a_removal_after_the_notice_by_someone_else_or_before_it_is_not_explained_by_it() -> None:
    notice = Comments([noticed()])
    later_by_a_person = manual_run.QueueView("removed", "taken out by dev", True, at="2026-12-18T02:00:00Z", by="dev")
    assert row_for(notice, queue=later_by_a_person) == later_by_a_person, "the same commit, queued and removed again"
    failed_checks = manual_run.QueueView(
        "removed", "checks failed: unit", False, at="2026-12-18T02:00:00Z", by="github-merge-queue[bot]"
    )
    assert row_for(notice, queue=failed_checks) == failed_checks
    before = manual_run.QueueView("removed", "x", True, at="2026-12-18T01:00:00Z", by="osac-ci")
    assert row_for(notice, queue=before) == before, "a removal from before the notice is another removal"
    unknown = manual_run.QueueView("removed", "x", True)
    assert row_for(notice, queue=unknown) == unknown, "who and when unknown: not explained by it"
    mine = row_for(notice)
    assert mine.detail.startswith("it conflicts with #5"), "the app's own removal, after the notice: explained"
    as_bot = manual_run.QueueView("removed", "x", True, at="2026-12-18T01:18:10Z", by="osac-ci[bot]")
    assert row_for(notice, queue=as_bot).detail.startswith("it conflicts with #5"), "the login with or without [bot]"
    assert row_for(notice, queue=manual_run.QueueView("queued", "position 1")).state == "queued", "back in the queue"


def test_the_comments_are_read_only_for_a_removal() -> None:
    class Never:
        def request(self, *_a: Any, **_k: Any) -> Response:
            raise AssertionError("no comment is read for a pull request that is not removed")

    for queue in (manual_run.QueueView("none"), manual_run.QueueView("queued", "position 1")):
        assert manual_run._with_conflict_notice(Never(), "o/r", 7, pull(), queue, BOT) == queue  # type: ignore[arg-type]  # noqa: SLF001
