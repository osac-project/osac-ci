"""Take a pull request out of the merge queue when it conflicts with an entry ahead of it, and say so.

GitHub removes a queued pull request that does not merge, but not always at once: osac #2887 sat in the queue for about
seven hours before it was removed for a merge conflict, and the removal says "merge conflict", not with whom. This
looks when the pull request is queued, with a real merge: the entries ahead are applied to the base branch in queue
order, as the queue does, and then the pull request is merged into the result (``git merge-tree``, which writes objects
and touches no working tree, so no pull request file is read or run). A conflict that comes only from the entries ahead
(the pull request merges into the base branch alone) takes it out of the queue, turns off its auto-merge (else it goes
straight back in), tells its author in a new comment, and the status block of the control comment says why
(``queue_notice.py``).

Only what is certain is acted on: a conflict with the base branch alone is GitHub's to report, an entry ahead that does
not merge on its own is skipped (it has its own check), and a pull request whose head moved while this looked is left.
Without ``remove`` it only says what it would do.
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from osac_ci.github.api import GitHubClient, GitHubError, check_repo, get
from osac_ci.manual_run import BOT_LOGIN, refresh_status
from osac_ci.queue_notice import comment_text, not_removed_text

SHA = re.compile(r"[0-9a-f]{40}")
FILES_MAX = 200  # conflicting files kept: a conflict this wide is told as "many files"
GIT_TIMEOUT = 120
QUEUE = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    id state baseRefName headRefOid author { login } autoMergeRequest { enabledAt }
    mergeQueueEntry { position mergeQueue {
      entries(first: 100) { nodes { position pullRequest { number headRefOid } } } } }
  } }
}"""
DEQUEUE = "mutation($id: ID!) { dequeuePullRequest(input: {id: $id}) { mergeQueueEntry { id } } }"
AUTO_MERGE_OFF = (
    "mutation($id: ID!) { disablePullRequestAutoMerge(input: {pullRequestId: $id}) { pullRequest { id } } }"
)


class GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class Merged:
    tree: str
    conflicted: tuple[str, ...] = ()  # the files that conflict (the first ones: see ``total``)
    failed: bool = False  # git said the merge conflicts (exit status 1), whether or not it names a file
    total: int = 0  # how many files conflict, when ``conflicted`` was cut short

    @property
    def conflict(self) -> bool:
        return self.failed or bool(self.conflicted)


@dataclass(frozen=True)
class Conflict:
    files: tuple[str, ...]  # what does not merge
    with_prs: tuple[int, ...]  # the entries ahead that changed those files (all of them when none can be named)
    shared: Mapping[int, tuple[str, ...]] = field(default_factory=dict)  # per entry ahead: its files among ``files``
    total: int = 0  # how many files conflict (``files`` is cut at FILES_MAX)


class Git:
    """The few git commands this needs, in one repository, run without a shell. Objects only: nothing is checked out.

    With a ``token`` every command can reach GitHub (a partial clone fetches a file's contents when a merge needs them).
    The token goes in through the environment, not the command line or the configuration of the clone."""

    def __init__(self, directory: Path, token: str = "") -> None:
        self._dir = directory
        header = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        self._auth = (
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {header}",
            }
            if token
            else {}
        )

    @staticmethod
    def prepare(directory: Path, url: str, token: str = "") -> Git:
        """An empty partial clone of ``url`` (no files, no history yet): ``fetch`` brings what a look needs."""
        directory.mkdir(parents=True, exist_ok=True)
        git = Git(directory, token)
        if not (directory / ".git").exists():
            git._run("init", "-q")  # noqa: SLF001
            git._run("remote", "add", "origin", url)  # noqa: SLF001
            git._run("config", "extensions.partialClone", "origin")  # noqa: SLF001
            git._run("config", "remote.origin.promisor", "true")  # noqa: SLF001
        return git

    def _exec(self, *args: str, ok: Sequence[int] = (0,)) -> tuple[int, bytes]:
        env = {
            **os.environ,
            **self._auth,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "osac-ci", "GIT_AUTHOR_EMAIL": "osac-ci@users.noreply.github.com",
            "GIT_COMMITTER_NAME": "osac-ci", "GIT_COMMITTER_EMAIL": "osac-ci@users.noreply.github.com",
        }  # fmt: skip
        try:
            done = subprocess.run(  # noqa: S603 - fixed program, arguments are shas and refs checked by the caller
                ["git", "-C", str(self._dir), *args], capture_output=True, env=env, timeout=GIT_TIMEOUT, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError(f"git {args[0]}: {type(exc).__name__}") from exc
        if done.returncode not in ok:
            raise GitError(f"git {args[0]} failed ({done.returncode}): {done.stderr.decode(errors='replace')[:300]}")
        return done.returncode, done.stdout

    def _run(self, *args: str, ok: Sequence[int] = (0,)) -> bytes:
        return self._exec(*args, ok=ok)[1]

    def fetch(self, shas: Sequence[str]) -> None:
        """Fetch commits by their ids from ``origin`` (the commits of pull requests are reachable from the
        ``refs/pull`` refs GitHub keeps)."""
        self._run("fetch", "--no-tags", "--filter=blob:none", "origin", *shas)

    def has(self, sha: str) -> bool:
        return SHA.fullmatch(sha) is not None and self._probe(sha)

    def _probe(self, sha: str) -> bool:
        try:
            self._run("cat-file", "-e", f"{sha}^{{commit}}")
        except GitError:
            return False
        return True

    def merge_tree(self, ours: str, theirs: str) -> Merged:
        """Merge two commits the way a merge does, without touching anything: the tree written and the conflicting
        files. Exit status 1 is a conflict; anything else that is not 0 is an error."""
        code, out = self._exec("merge-tree", "--write-tree", "-z", "--name-only", ours, theirs, ok=(0, 1))
        head, _, _ = out.partition(b"\0\0")
        parts = [p.decode(errors="replace") for p in head.split(b"\0") if p]
        # The status is the word: git can answer 1 for a conflict that names no file (a directory rename), and an
        # empty list of files must not be read as a clean merge.
        return Merged(parts[0], tuple(parts[1 : FILES_MAX + 1]), code == 1, len(parts) - 1)

    def squash(self, parent: str, tree: str) -> str:
        """A commit with one parent and this tree: what the queue makes of an entry (its change on top of the ones
        before)."""
        return self._run("commit-tree", tree, "-p", parent, "-m", "queue entry").decode().strip()

    def changed(self, base: str, head: str) -> frozenset[str]:
        """The files ``head`` changed since it left ``base``."""
        out = self._run("diff", "-z", "--name-only", f"{base}...{head}")
        return frozenset(p.decode(errors="replace") for p in out.split(b"\0") if p)


def find_conflict(git: Git, base: str, ahead: Sequence[tuple[int, str]], head: str) -> Conflict | None:
    """Whether ``head`` stops merging because of the entries ``ahead`` (number, head commit, in queue order) on
    ``base``. None when it merges, and when it does not merge into ``base`` alone (that is not about the queue)."""
    tip = base
    applied: list[tuple[int, str]] = []
    for number, sha in ahead:
        merged = git.merge_tree(tip, sha)
        if merged.conflict:
            continue  # it does not merge on its own: the queue has its own word for it, this one is not judged by it
        tip = git.squash(tip, merged.tree)
        applied.append((number, sha))
    result = git.merge_tree(tip, head)
    if not result.conflict or git.merge_tree(base, head).conflict:
        return None
    # Who is it with? Each entry alone on the base branch against the pull request names the ones that conflict by
    # themselves; a conflict that only the entries together cause is told by the files they changed.
    shared: dict[int, tuple[str, ...]] = {}
    for number, sha in applied:
        alone = git.merge_tree(base, sha)
        if alone.conflict:
            continue
        pair = git.merge_tree(git.squash(base, alone.tree), head)
        if pair.conflict:
            shared[number] = pair.conflicted
    if not shared:
        files = set(result.conflicted)
        shared = {n: tuple(sorted(files & git.changed(base, sha))) for n, sha in applied}
        shared = {n: found for n, found in shared.items() if found}
    total = max(result.total, len(result.conflicted))
    return Conflict(result.conflicted, tuple(shared) or tuple(n for n, _ in applied), shared, total)


# --- the queue and the pull request, from GitHub ---------------------------------------------------------------------


@dataclass(frozen=True)
class Queued:
    """The pull request as the queue holds it."""

    node_id: str
    author: str
    base: str
    head: str
    position: int
    ahead: tuple[tuple[int, str], ...]  # (number, head commit) of the entries before it, in order
    auto_merge: bool


def read_queue(client: GitHubClient, repo: str, number: int) -> Queued | None:
    """None when the pull request is not in the queue (or is not open)."""
    owner, _, name = check_repo(repo).partition("/")
    response = client.request(
        "POST", "/graphql", body={"query": QUEUE, "variables": {"owner": owner, "name": name, "number": int(number)}}
    )
    data = response.data if isinstance(response.data, Mapping) else {}
    if response.status != 200 or data.get("errors"):
        raise GitHubError(response.status, f"reading the merge queue entry of #{number} failed")
    pull = ((data.get("data") or {}).get("repository") or {}).get("pullRequest")
    entry = pull.get("mergeQueueEntry") if isinstance(pull, Mapping) else None
    if not isinstance(pull, Mapping) or pull.get("state") != "OPEN" or not isinstance(entry, Mapping):
        return None
    position = entry.get("position")
    nodes = (((entry.get("mergeQueue") or {}).get("entries") or {}).get("nodes")) or []
    ahead: list[tuple[int, int, str]] = []
    for node in nodes:
        item = node.get("pullRequest") if isinstance(node, Mapping) else None
        where = node.get("position") if isinstance(node, Mapping) else None
        if isinstance(item, Mapping) and isinstance(where, int) and isinstance(position, int) and where < position:
            ahead.append((where, int(item.get("number") or 0), str(item.get("headRefOid") or "")))
    author = pull.get("author")
    return Queued(
        str(pull.get("id") or ""),
        str(author.get("login") or "") if isinstance(author, Mapping) else "",
        str(pull.get("baseRefName") or ""),
        str(pull.get("headRefOid") or ""),
        int(position) if isinstance(position, int) else 0,
        tuple((n, sha) for _, n, sha in sorted(ahead)),
        pull.get("autoMergeRequest") is not None,
    )


def _mutate(client: GitHubClient, query: str, node_id: str, what: str) -> None:
    response = client.request("POST", "/graphql", body={"query": query, "variables": {"id": node_id}})
    data = response.data if isinstance(response.data, Mapping) else {}
    if response.status != 200 or data.get("errors"):
        errors = data.get("errors")
        said = (
            "; ".join(str(e.get("message", ""))[:160] for e in errors[:2] if isinstance(e, Mapping))
            if isinstance(errors, list)
            else ""
        )
        raise GitHubError(response.status, f"{what} failed" + (f": {said}" if said else ""))


@dataclass(frozen=True)
class Outcome:
    state: str  # not-queued | nothing-ahead | not-fetched | clean | conflict | removed
    detail: str = ""
    conflict: Conflict | None = None
    done: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        found = self.conflict
        return {
            "state": self.state, "detail": self.detail, "done": list(self.done),
            "with": list(found.with_prs) if found else [], "files": list(found.files) if found else [],
            "files_total": found.total if found else 0,
        }  # fmt: skip


def run(
    client: GitHubClient,
    repo: str,
    number: int,
    git: Git,
    *,
    remove: bool = False,
    bot: str = BOT_LOGIN,
    edit_client: GitHubClient | None = None,
    org_client: GitHubClient | None = None,
    fetch: bool = False,
) -> Outcome:
    """Look at a queued pull request and, with ``remove``, take it out when the entries ahead make it conflict."""
    repo = check_repo(repo)
    queued = read_queue(client, repo, number)
    if queued is None:
        return Outcome("not-queued", "the pull request is not in the merge queue")
    if not queued.ahead:
        return Outcome("nothing-ahead", "no entry is ahead of it")
    base = _base_tip(client, repo, queued.base)
    wanted = [base, *(sha for _, sha in queued.ahead), queued.head]
    if not all(SHA.fullmatch(s) for s in wanted):
        return Outcome("not-fetched", "a commit of the queue is not a commit id")
    missing = [s for s in wanted if not git.has(s)]
    if missing and fetch:
        try:
            git.fetch(missing)
        except GitError as exc:
            return Outcome("not-fetched", f"the commits could not be fetched: {exc}")
        missing = [s for s in wanted if not git.has(s)]
    if missing:
        return Outcome("not-fetched", f"{len(missing)} commit(s) of the queue are not in the clone")
    conflict = find_conflict(git, base, queued.ahead, queued.head)
    if conflict is None:
        return Outcome("clean", "it merges with the entries ahead of it")
    named = ", ".join(f"#{n}" for n in conflict.with_prs)
    detail = f"it conflicts with {named} ahead of it in {max(conflict.total, len(conflict.files))} file(s)"
    if not remove:
        return Outcome("conflict", detail + " (not removed: removal is off)", conflict)
    # The head the answer was about must still be the head: a push takes the pull request out of the queue by itself.
    now = read_queue(client, repo, number)
    if (
        now is None
        or (now.head, now.ahead) != (queued.head, queued.ahead)
        or _base_tip(client, repo, queued.base) != base
    ):
        return Outcome("conflict", detail + " (it changed while it was looked at: left as it is)", conflict)

    # The comment goes first: the status block reads it, and the runs that the removal itself starts (``dequeued``,
    # ``auto_merge_disabled``) rewrite the block from what is there. If the removal fails, the comment goes again.
    def said(auto_merge_off: bool) -> str:
        return comment_text(
            queued.head, queued.author, conflict.with_prs, conflict.shared, conflict.files, queued.base,
            auto_merge_off, max(conflict.total, len(conflict.files)),
        )  # fmt: skip

    posted = client.request("POST", f"/repos/{repo}/issues/{int(number)}/comments", body={"body": said(True)})
    if posted.status != 201:
        raise GitHubError(posted.status, "posting the comment that says why")
    comment_id = posted.data.get("id") if isinstance(posted.data, Mapping) else None
    done = ["said why in a new comment"]
    try:
        _mutate(client, DEQUEUE, queued.node_id, "taking it out of the merge queue")
    except GitHubError:
        if comment_id is not None:
            _retract(client, repo, comment_id, not_removed_text(queued.author, conflict.with_prs, queued.base))
        raise
    done.append("took it out of the merge queue")
    try:
        _mutate(client, AUTO_MERGE_OFF, queued.node_id, "turning auto-merge off")
    except GitHubError:
        # It is out of the queue, so the comment stays; it must not say what did not happen.
        if comment_id is not None:
            _edit(client, repo, comment_id, said(False))
        raise
    done.append("turned auto-merge off")
    refreshed = refresh_status(client, repo, number, bot=bot, edit_client=edit_client, org_client=org_client)
    done.append(f"status block {refreshed}")
    return Outcome("removed", detail, conflict, tuple(done))


def _edit(client: GitHubClient, repo: str, comment_id: object, text: str) -> bool:
    """Change a comment. Whatever goes wrong here must not hide the error that made it necessary, so it is only said."""
    try:
        return client.request("PATCH", f"/repos/{repo}/issues/comments/{comment_id}", body={"body": text}).status == 200
    except GitHubError:
        return False


def _retract(client: GitHubClient, repo: str, comment_id: object, apology: str) -> None:
    """The comment said the pull request was taken out and it was not: delete it, or when it cannot be deleted make
    it say what is true (without the marker, so the status block does not read it as a removal)."""
    try:
        if client.request("DELETE", f"/repos/{repo}/issues/comments/{comment_id}").status in (204, 404):
            return
    except GitHubError:
        pass
    _edit(client, repo, comment_id, apology)


def _base_tip(client: GitHubClient, repo: str, branch: str) -> str:
    """The commit the base branch is at now."""
    ref = get(client, f"/repos/{repo}/git/ref/heads/{urllib.parse.quote(branch, safe='/')}")
    obj = ref.get("object") if isinstance(ref, Mapping) else None
    return str(obj.get("sha") or "") if isinstance(obj, Mapping) else ""
