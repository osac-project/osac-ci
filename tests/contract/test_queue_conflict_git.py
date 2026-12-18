"""A pull request that conflicts with an entry ahead of it in the merge queue, against real git repositories and a fake
GitHub: the merge, the fetch, the removal and its failures, and the command. (The words and the pure rules are in
tests/unit/test_queue_conflict_rules.py.)"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from osac_ci import queue_conflict as qc
from osac_ci.github.api import GitHubError, Response, TransportError
from osac_ci.queue_notice import comment_text, marker

pytestmark = pytest.mark.skipif(
    subprocess.run(["git", "merge-tree", "-h"], capture_output=True, check=False).returncode not in (0, 129),
    reason="git merge-tree --write-tree needs git 2.38",
)


BOT = "osac-ci[bot]"


HEAD = "c" * 40


class Repo:
    """A repository on disk: ``main`` and the branches of pull requests, each a commit on top of the base."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.write("f.txt", "a\nb\nc\nd\ne\n")
        self.write("g.txt", "x\ny\nz\n")
        self.commit("base")
        self.base = self.sha("HEAD")

    def git(self, *args: str) -> str:
        done = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True, text=True, check=True)
        return done.stdout.strip()

    def sha(self, ref: str) -> str:
        return self.git("rev-parse", ref)

    def write(self, name: str, text: str) -> None:
        (self.path / name).parent.mkdir(parents=True, exist_ok=True)
        (self.path / name).write_text(text)

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def branch(self, name: str, files: Mapping[str, str], start: str = "main") -> str:
        """A branch from ``start`` with these files written, as one commit; returns its commit."""
        self.git("checkout", "-q", "-b", name, start)
        for file, text in files.items():
            self.write(file, text)
        self.commit(name)
        head = self.sha("HEAD")
        self.git("checkout", "-q", "main")
        return head

    def advance_main(self, files: Mapping[str, str]) -> str:
        for file, text in files.items():
            self.write(file, text)
        self.commit("main moves")
        return self.sha("HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "r")


def check(repo: Repo, ahead: list[tuple[int, str]], head: str, base: str | None = None) -> qc.Conflict | None:
    return qc.find_conflict(qc.Git(repo.path), base or repo.base, ahead, head)


F1 = "a\nB1\nc\nd\ne\n"  # the first entry changes line b


F2 = "a\nB2\nc\nd\ne\n"  # the pull request changes the same line, differently


FE = "a\nb\nc\nd\nE\n"  # a change far from line b


def test_a_pull_request_that_changes_what_an_entry_ahead_changed_conflicts_with_that_entry(repo: Repo) -> None:
    first = repo.branch("p1", {"f.txt": F1})
    second = repo.branch("p2", {"g.txt": "x\nY\nz\n"})
    mine = repo.branch("p3", {"f.txt": F2})
    found = check(repo, [(1, first), (2, second)], mine)
    assert found is not None
    assert found.files == ("f.txt",) and found.with_prs == (1,), "the entry that changed f.txt, not the other"
    assert found.shared == {1: ("f.txt",)}


def test_a_pull_request_that_merges_with_every_entry_ahead_is_left_alone(repo: Repo) -> None:
    first = repo.branch("p1", {"f.txt": F1})
    mine = repo.branch("p2", {"f.txt": FE})
    assert check(repo, [(1, first)], mine) is None


def test_a_conflict_with_the_base_branch_alone_is_not_about_the_queue(repo: Repo) -> None:
    first = repo.branch("p1", {"g.txt": "x\nY\nz\n"})
    mine = repo.branch("p2", {"f.txt": F2})
    moved = repo.advance_main({"f.txt": F1})
    assert check(repo, [(1, first)], mine, base=moved) is None, "GitHub reports that one itself"


def test_the_entries_ahead_are_applied_in_order_so_a_conflict_with_the_second_names_the_second(repo: Repo) -> None:
    first = repo.branch("p1", {"f.txt": FE})
    second = repo.branch("p2", {"f.txt": "A\nb\nc\nd\ne\n"})
    mine = repo.branch("p3", {"f.txt": "A2\nb\nc\nd\ne\n"})
    found = check(repo, [(1, first), (2, second)], mine)
    assert found is not None and found.with_prs == (2,)


def test_an_entry_ahead_that_does_not_merge_on_its_own_is_skipped_not_blamed(repo: Repo) -> None:
    first = repo.branch("p1", {"f.txt": F1})
    clashing = repo.branch("p2", {"f.txt": F2})  # conflicts with the entry before it: it has its own check
    mine = repo.branch("p3", {"f.txt": "a\nB3\nc\nd\ne\n"})
    found = check(repo, [(1, first), (2, clashing)], mine)
    assert found is not None and found.with_prs == (1,), "only entries that were applied can be the cause"


def test_a_pull_request_that_carries_the_commits_of_an_entry_ahead_does_not_conflict_with_it(repo: Repo) -> None:
    """A stack: the pull request has the commit of the one ahead as its own history. Both sides made the same change."""
    first = repo.branch("p1", {"f.txt": F1})
    repo.git("checkout", "-q", "-b", "p2", "p1")
    repo.write("g.txt", "x\nY\nz\n")
    repo.commit("p2")
    stacked = repo.sha("HEAD")
    repo.git("checkout", "-q", "main")
    assert check(repo, [(1, first)], stacked) is None


def test_file_names_with_spaces_and_odd_characters_are_kept_whole(repo: Repo) -> None:
    name = "dir with space/it's a file.txt"
    (repo.path / "dir with space").mkdir()
    repo.write(name, "1\n2\n3\n")
    repo.commit("odd name")
    base = repo.sha("HEAD")
    first = repo.branch("p1", {name: "1\nTWO\n3\n"}, start=base)
    mine = repo.branch("p2", {name: "1\nDOS\n3\n"}, start=base)
    found = check(repo, [(1, first)], mine, base=base)
    assert found is not None and found.files == (name,)


def test_nothing_is_written_to_the_working_tree_or_the_branches(repo: Repo) -> None:
    first = repo.branch("p1", {"f.txt": F1})
    mine = repo.branch("p2", {"f.txt": F2})
    before = (repo.git("status", "--porcelain"), repo.git("for-each-ref"))
    assert check(repo, [(1, first)], mine) is not None
    assert (repo.git("status", "--porcelain"), repo.git("for-each-ref")) == before


def test_git_that_cannot_run_is_an_error_not_a_verdict(tmp_path: Path) -> None:
    with pytest.raises(qc.GitError):
        qc.Git(tmp_path / "not-a-repository").merge_tree("a" * 40, "b" * 40)


class Gh:
    """GitHub for ``run``: the queue of one pull request, the mutations, the comment, and the tip of the base branch."""

    def __init__(self, base: str, ahead: list[tuple[int, str]], head: str, queued: bool = True) -> None:
        self.base, self.ahead, self.head, self.queued = base, ahead, head, queued
        self.calls: list[str] = []
        self.moved_to: str | None = None  # the head after the first read, as when a push comes in while it is looked at
        self.reads = 0
        self.comment: str = ""
        self.refused: str = ""
        self.ahead_after: list[tuple[int, str]] | None = None  # the entries ahead at the second read
        self.base_after: str | None = None  # the tip of the base branch at the second read
        self.base_reads = 0
        self.base_name = "main"
        self.delete_status = 204  # what GitHub answers to taking the comment back; a transport error when it is 0
        self.patch_fails = False
        self.ref_paths: list[str] = []

    def queue(self) -> dict[str, Any]:
        self.reads += 1
        head = self.head if self.moved_to is None or self.reads == 1 else self.moved_to
        ahead = self.ahead if self.ahead_after is None or self.reads == 1 else self.ahead_after
        nodes = [{"position": i + 1, "pullRequest": {"number": n, "headRefOid": s}} for i, (n, s) in enumerate(ahead)]
        # the queue lists every entry, the pull request's own and one behind it too: only the ones before it count
        nodes += [{"position": len(nodes) + 1, "pullRequest": {"number": 7, "headRefOid": head}}]
        nodes += [{"position": len(nodes) + 1, "pullRequest": {"number": 99, "headRefOid": "9" * 40}}]
        entry = {"position": len(ahead) + 1, "mergeQueue": {"entries": {"nodes": nodes}}} if self.queued else None
        pull = {"id": "PR_node", "state": "OPEN", "baseRefName": self.base_name, "headRefOid": head,
                "author": {"login": "dev"}, "autoMergeRequest": {"enabledAt": "t"},
                "mergeQueueEntry": entry}  # fmt: skip
        return {"data": {"repository": {"pullRequest": pull}}}

    def request(self, method: str, path: str, *, params: Any = None, body: Any = None) -> Response:
        self.calls.append(f"{method} {path}")
        if path == "/graphql":
            text = body["query"]
            if "dequeuePullRequest" in text or "disablePullRequestAutoMerge" in text:
                self.calls.append("dequeue" if "dequeue" in text else "auto-merge-off")
                return Response(
                    200 if not self.refused else 403, {"errors": [{}]} if self.refused else {"data": {}}, {}
                )
            return Response(200, self.queue(), {})
        if method == "GET" and "/git/ref/heads/" in path:
            self.ref_paths.append(path)
            self.base_reads += 1
            tip = self.base if self.base_after is None or self.base_reads == 1 else self.base_after
            return Response(200, {"object": {"sha": tip}}, {})
        if method == "POST" and path.endswith("/issues/7/comments"):
            self.comment = body["body"]
            return Response(201, {"id": 1}, {})
        if method == "PATCH" and path.endswith("/issues/comments/1"):
            if self.patch_fails:
                raise TransportError("reset")
            self.comment = body["body"]
            return Response(200, {"id": 1}, {})
        if method == "DELETE" and path.endswith("/issues/comments/1"):
            if self.delete_status == 0:
                raise TransportError("reset")
            if self.delete_status == 204:
                self.comment = ""
            return Response(self.delete_status, {}, {})
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture(autouse=True)
def no_panel(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(qc, "refresh_status", lambda *a, **k: seen.append("refresh") or "updated")
    return seen


def go(gh: Gh, repo: Repo, *, remove: bool = True) -> qc.Outcome:
    return qc.run(gh, "o/r", 7, qc.Git(repo.path), remove=remove, bot=BOT)  # type: ignore[arg-type]


def conflicting(repo: Repo) -> Gh:
    first = repo.branch("p1", {"f.txt": F1})
    mine = repo.branch("p2", {"f.txt": F2})
    return Gh(repo.base, [(5, first)], mine)


def test_a_conflicting_entry_is_taken_out_with_auto_merge_off_a_comment_and_the_panel_refreshed(
    repo: Repo, no_panel: list[str]
) -> None:
    gh = conflicting(repo)
    done = go(gh, repo)
    assert done.state == "removed" and done.conflict is not None and done.conflict.with_prs == (5,)
    assert [c for c in gh.calls if c in ("dequeue", "auto-merge-off")] == ["dequeue", "auto-merge-off"]
    assert gh.calls.index("POST /repos/o/r/issues/7/comments") < gh.calls.index("dequeue"), (
        "the comment is first: the runs that the removal starts rewrite the status block from what is there"
    )
    assert marker(gh.head) in gh.comment and "@dev" in gh.comment and "#5" in gh.comment and "`f.txt`" in gh.comment
    assert no_panel == ["refresh"], "the status block is rewritten after the comment, which it reads"


def test_without_remove_it_only_says_what_it_found(repo: Repo, no_panel: list[str]) -> None:
    gh = conflicting(repo)
    done = go(gh, repo, remove=False)
    assert done.state == "conflict" and "removal is off" in done.detail
    assert "dequeue" not in gh.calls and not gh.comment and no_panel == []


def test_a_clean_entry_and_an_entry_with_nothing_ahead_are_left_alone(repo: Repo) -> None:
    first = repo.branch("p1", {"f.txt": F1})
    mine = repo.branch("p2", {"f.txt": FE})
    clean = go(Gh(repo.base, [(5, first)], mine), repo)
    assert clean.state == "clean"
    alone = go(Gh(repo.base, [], mine), repo)
    assert alone.state == "nothing-ahead"


def test_a_pull_request_that_is_not_in_the_queue_is_not_touched(repo: Repo) -> None:
    gh = conflicting(repo)
    gh.queued = False
    assert go(gh, repo).state == "not-queued" and "dequeue" not in gh.calls


def test_a_commit_missing_from_the_clone_is_not_a_conflict(repo: Repo) -> None:
    gh = conflicting(repo)
    gh.ahead = [(5, "d" * 40)]
    done = go(gh, repo)
    assert done.state == "not-fetched" and "dequeue" not in gh.calls


def test_a_pull_request_that_moved_while_it_was_looked_at_is_left_as_it_is(repo: Repo) -> None:
    gh = conflicting(repo)
    gh.moved_to = "e" * 40
    done = go(gh, repo)
    assert done.state == "conflict" and "changed while" in done.detail and "dequeue" not in gh.calls


def test_a_refused_removal_is_an_error_and_the_comment_that_said_it_was_done_is_taken_back(repo: Repo) -> None:
    gh = conflicting(repo)
    gh.refused = "yes"
    with pytest.raises(GitHubError):
        go(gh, repo)
    assert "DELETE /repos/o/r/issues/comments/1" in gh.calls and not gh.comment


def test_the_command_prints_what_it_found_and_removes_only_when_asked(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from osac_ci import cli

    gh = conflicting(repo)
    monkeypatch.setattr(cli, "build_client", lambda **_: gh)
    monkeypatch.setattr(cli, "build_edit_client", lambda: None)
    monkeypatch.setattr(cli, "build_org_client", lambda **_: None)
    args = ["queue-conflict", "--repo", "o/r", "--number", "7", "--git-dir", str(repo.path)]  # the clone is there
    assert cli.main(args) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["state"] == "conflict" and found["with"] == [5] and found["files"] == ["f.txt"] and found["done"] == []
    assert "dequeue" not in gh.calls, "without --remove nothing is changed"
    assert cli.main([*args, "--remove"]) == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed["state"] == "removed" and "took it out of the merge queue" in removed["done"]
    assert "dequeue" in gh.calls


def test_the_command_fails_visibly_when_github_cannot_be_read(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from osac_ci import cli

    class Down:
        def request(self, *_a: Any, **_k: Any) -> Response:
            return Response(502, {}, {})

    monkeypatch.setattr(cli, "build_client", lambda **_: Down())
    monkeypatch.setattr(cli, "build_edit_client", lambda: None)
    monkeypatch.setattr(cli, "build_org_client", lambda **_: None)
    code = cli.main(["queue-conflict", "--repo", "o/r", "--number", "7", "--git-dir", str(repo.path), "--remove"])
    assert code == 3 and "queue-conflict failed" in capsys.readouterr().err


def test_commits_the_clone_lacks_are_fetched_by_their_ids_from_origin(repo: Repo, tmp_path: Path) -> None:
    first = repo.branch("p1", {"f.txt": F1})
    mine = repo.branch("p2", {"f.txt": F2})
    for number, sha in ((5, first), (7, mine)):  # as GitHub keeps them: only under refs/pull, no branch
        repo.git("update-ref", f"refs/pull/{number}/head", sha)
    repo.git("branch", "-q", "-D", "p1", "p2")
    repo.git("config", "uploadpack.allowAnySHA1InWant", "true")
    repo.git("config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", "--no-local", "--no-checkout", str(repo.path), str(clone)], check=True)
    git = qc.Git(clone, "token-for-github-only")
    assert not git.has(first) and not git.has(mine), "a pull request's commits are not in a plain clone"
    git.fetch([first, mine])
    assert git.has(first) and git.has(mine)
    assert qc.find_conflict(git, repo.base, [(5, first)], mine) is not None
    assert "token-for-github-only" not in (clone / ".git" / "config").read_text(), "the token stays out of the clone"


def test_an_empty_partial_clone_is_made_and_filled_with_what_a_look_needs(repo: Repo, tmp_path: Path) -> None:
    first = repo.branch("p1", {"f.txt": F1})
    mine = repo.branch("p2", {"f.txt": F2})
    for number, sha in ((5, first), (7, mine)):
        repo.git("update-ref", f"refs/pull/{number}/head", sha)
    repo.git("branch", "-q", "-D", "p1", "p2")
    repo.git("config", "uploadpack.allowAnySHA1InWant", "true")
    repo.git("config", "uploadpack.allowFilter", "true")
    git = qc.Git.prepare(tmp_path / "made", f"file://{repo.path}", "tok")
    assert qc.Git.prepare(tmp_path / "made", f"file://{repo.path}", "tok") is not None, (
        "a clone that is there is reused"
    )
    git.fetch([repo.base, first, mine])
    assert qc.find_conflict(git, repo.base, [(5, first)], mine) is not None
    assert "tok" not in (tmp_path / "made" / ".git" / "config").read_text()


def test_a_commit_that_cannot_be_fetched_is_not_a_conflict_and_nothing_is_changed(repo: Repo, tmp_path: Path) -> None:
    gh = conflicting(repo)
    clone = tmp_path / "empty"
    subprocess.run(["git", "init", "-q", str(clone)], check=True)  # no origin at all: a fetch fails
    done = qc.run(gh, "o/r", 7, qc.Git(clone), remove=True, bot=BOT, fetch=True)  # type: ignore[arg-type]
    assert done.state == "not-fetched" and "dequeue" not in gh.calls and not gh.comment
    not_asked = qc.run(gh, "o/r", 7, qc.Git(clone), remove=True, bot=BOT)  # type: ignore[arg-type]
    assert not_asked.state == "not-fetched" and "commit(s)" in not_asked.detail


def test_auto_merge_that_cannot_be_turned_off_leaves_the_comment_but_not_the_claim_that_it_was(repo: Repo) -> None:
    gh = conflicting(repo)

    class Half(Gh):
        def request(self, method: str, path: str, *, params: Any = None, body: Any = None) -> Response:
            if path == "/graphql" and "disablePullRequestAutoMerge" in body["query"]:
                self.calls.append("auto-merge-off")
                return Response(403, {"errors": [{}]}, {})
            return super().request(method, path, params=params, body=body)

    half = Half(gh.base, gh.ahead, gh.head)
    with pytest.raises(GitHubError):
        go(half, repo)
    assert "dequeue" in half.calls and half.comment, "it was taken out: the comment is true"
    assert not any(c.startswith("DELETE") for c in half.calls)
    assert "Auto-merge was turned off" not in half.comment, "what did not happen is not said"
    assert "could not be turned off" in half.comment and "#5" in half.comment, "and the rest is still there"


def test_what_github_says_about_a_refused_removal_is_in_the_error(repo: Repo) -> None:
    class Says(Gh):
        def request(self, method: str, path: str, *, params: Any = None, body: Any = None) -> Response:
            if path == "/graphql" and "dequeuePullRequest" in body["query"]:
                return Response(200, {"errors": [{"message": "Resource not accessible by integration"}]}, {})
            return super().request(method, path, params=params, body=body)

    gh = conflicting(repo)
    says = Says(gh.base, gh.ahead, gh.head)
    with pytest.raises(GitHubError, match="Resource not accessible by integration"):
        go(says, repo)


def test_a_queue_that_changed_while_the_merge_was_calculated_is_not_acted_on(repo: Repo) -> None:
    made = conflicting(repo)

    def fresh() -> Gh:
        return Gh(made.base, made.ahead, made.head)

    gone = fresh()
    gone.ahead_after = []  # the entry it conflicts with left the queue meanwhile
    done = go(gone, repo)
    assert done.state == "conflict" and "changed while" in done.detail
    assert "dequeue" not in gone.calls and not gone.comment
    other = fresh()
    other.ahead_after = [(5, "d" * 40)]  # another commit ahead
    assert go(other, repo).state == "conflict" and "dequeue" not in other.calls
    moved = fresh()
    moved.base_after = "e" * 40  # the base branch moved
    assert go(moved, repo).state == "conflict" and "dequeue" not in moved.calls
    still = fresh()
    assert go(still, repo).state == "removed", "nothing changed: it is acted on"


def test_git_says_conflict_by_its_exit_status_and_counts_every_file(repo: Repo) -> None:
    first = repo.branch("p1", {"f.txt": F1})
    clean = repo.branch("p2", {"f.txt": FE})
    mine = repo.branch("p3", {"f.txt": F2})
    git = qc.Git(repo.path)
    assert not git.merge_tree(first, clean).conflict and git.merge_tree(first, mine).conflict
    wide_a = repo.branch("w1", {f"many/{i}.txt": "a\n" for i in range(205)})
    wide_b = repo.branch("w2", {f"many/{i}.txt": "b\n" for i in range(205)})
    merged = git.merge_tree(wide_a, wide_b)
    assert merged.conflict and len(merged.conflicted) == qc.FILES_MAX and merged.total == 205
    found = qc.find_conflict(git, repo.base, [(1, wide_a)], wide_b)
    assert found is not None and found.total == 205 and len(found.files) == qc.FILES_MAX
    text = comment_text(HEAD, "dev", (1,), found.shared, found.files, "main", True, found.total)
    assert "- and 195 more" in text, "the real count, not the 190 that were kept"


def test_the_command_reports_the_real_number_of_conflicting_files(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from osac_ci import cli

    first = repo.branch("p1", {f"many/{i}.txt": "a\n" for i in range(205)})
    mine = repo.branch("p2", {f"many/{i}.txt": "b\n" for i in range(205)})
    monkeypatch.setattr(cli, "build_client", lambda **_: Gh(repo.base, [(5, first)], mine))
    monkeypatch.setattr(cli, "build_edit_client", lambda: None)
    monkeypatch.setattr(cli, "build_org_client", lambda **_: None)
    assert cli.main(["queue-conflict", "--repo", "o/r", "--number", "7", "--git-dir", str(repo.path)]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["files_total"] == 205 and len(found["files"]) == qc.FILES_MAX
    assert "in 205 file(s)" in found["detail"]


def test_the_name_of_the_base_branch_is_encoded_but_its_slashes_are_kept(repo: Repo) -> None:
    made = conflicting(repo)
    for name, wanted in (("release/0.5", "release/0.5"), ("odd #name?", "odd%20%23name%3F")):
        gh = Gh(made.base, made.ahead, made.head)
        gh.base_name = name
        go(gh, repo)
        assert gh.ref_paths and all(path == f"/repos/o/r/git/ref/heads/{wanted}" for path in gh.ref_paths), gh.ref_paths


def refused_dequeue(made: Gh, **how: Any) -> Gh:
    class Says(Gh):
        def request(self, method: str, path: str, *, params: Any = None, body: Any = None) -> Response:
            if path == "/graphql" and "dequeuePullRequest" in body["query"]:
                return Response(200, {"errors": [{"message": "Resource not accessible by integration"}]}, {})
            return super().request(method, path, params=params, body=body)

    gh = Says(made.base, made.ahead, made.head)
    for name, value in how.items():
        setattr(gh, name, value)
    return gh


def test_a_comment_that_cannot_be_taken_back_is_made_to_say_what_is_true_and_the_error_is_the_removals(
    repo: Repo,
) -> None:
    made = conflicting(repo)
    for how in ({"delete_status": 403}, {"delete_status": 0}):
        gh = refused_dequeue(made, **how)
        with pytest.raises(GitHubError, match="Resource not accessible by integration"):
            go(gh, repo)
        assert gh.comment, "it could not be deleted"
        assert marker(gh.head) not in gh.comment, "so it no longer reads as the notice of a removal"
        assert (
            "still queued" in gh.comment
            and "#5" in gh.comment
            and "taking it out of the merge queue failed" in gh.comment
        )


def test_a_cleanup_that_fails_altogether_still_ends_in_the_error_of_the_removal(repo: Repo) -> None:
    gh = refused_dequeue(conflicting(repo), delete_status=0, patch_fails=True)
    with pytest.raises(GitHubError, match="Resource not accessible by integration"):
        go(gh, repo)


def test_a_comment_that_can_be_deleted_is_deleted(repo: Repo) -> None:
    gh = refused_dequeue(conflicting(repo))
    with pytest.raises(GitHubError):
        go(gh, repo)
    assert not gh.comment and "DELETE /repos/o/r/issues/comments/1" in gh.calls
