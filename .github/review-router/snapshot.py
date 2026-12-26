"""What one pass reads from GitHub, and the plain data the rest of the router works on.

Two rounds of GraphQL, several objects per request:

1. every repository: branch rules, code owners, the merge queue, its open pull requests in
   brief, and its few most recently changed closed ones;
2. the open pull requests the router decides on, and the closed ones changed in the last
   hours, in full: comments, commits with the review bots' check runs, files, checks.

The closed ones are there for the quota: a bot that said "limit reached" on a pull request
that has since been merged is still at its limit.

Everything here is public data. Text from a pull request or a comment is only ever matched
against patterns; it is never run.
"""

from __future__ import annotations

import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any, Callable, Iterable
from urllib.parse import quote

from github import Api, ApiError
from ignored import Rules, coderabbit_rules, cubic_rules

CONTEXT = "bot-review"
# GitHub's ids of the two apps that report check runs. A check run carries the app that
# made it.
CODERABBIT_APP, CUBIC_APP = 347564, 1082092
CODERABBIT, CUBIC, CODEX = "coderabbitai", "cubic-dev-ai", "chatgpt-codex-connector"

REPOS_PER_QUERY = 6
PRS_PER_QUERY = 4
WORKERS = 4
MAX_PAGES = 10
# Further pages of the short list of a repository's open pull requests, so 1,000 in all.
MAX_OPEN_PAGES = 9
# Pull requests read in full in one run, over all repositories. Each costs under a point,
# and the job's token has 1,000 an hour, which is 83 for each of twelve runs. When there are
# more, some of the places go to a part of them in turn, and at most so many to closed ones.
MAX_FULL, IN_TURN, MAX_CLOSED = 60, 20, 10
# Closed pull requests are read in full when they changed within this time.
RECENT = timedelta(hours=2)

OPEN_FIELDS = "pageInfo { hasNextPage endCursor } nodes { number isDraft baseRefName headRefOid updatedAt }"
REPO_FRAGMENT = """
fragment R on Repository {
  nameWithOwner
  defaultBranchRef { name rules(first: 50) { nodes { type parameters {
    __typename ... on RequiredStatusChecksParameters { requiredStatusChecks { context integrationId } }
  } } } }
  owners: object(expression: "HEAD:.github/CODEOWNERS") { ... on Blob { text } }
  coderabbit: object(expression: "HEAD:.coderabbit.yaml") { ... on Blob { text } }
  mergeQueue { entries(first: 100) { nodes {
    position
    headCommit { oid status { context(name: "bot-review") { state description } } }
    pullRequest { number headRefOid }
  } } }
  open: pullRequests(states: OPEN, first: 100, orderBy: {field: UPDATED_AT, direction: DESC}) {
    OPEN_FIELDS
  }
  closed: pullRequests(states: [MERGED, CLOSED], first: 5, orderBy: {field: UPDATED_AT, direction: DESC}) {
    nodes { number updatedAt commits(last: 1) { nodes { commit { oid
      cubic: checkSuites(first: 1, filterBy: {appId: 1082092}) { nodes { checkRuns(first: 5, filterBy: {checkType: ALL}) { nodes {
        name status conclusion startedAt completedAt title summary detailsUrl } } } }
    } } } }
  }
}
""".replace("OPEN_FIELDS", OPEN_FIELDS)

COMMENT_FIELDS = """pageInfo { hasPreviousPage startCursor }
    nodes { databaseId author { __typename login } authorAssociation editor { login } createdAt lastEditedAt body }"""
FILE_FIELDS = "totalCount pageInfo { hasNextPage endCursor } nodes { path additions deletions changeType }"
CHECK_FIELDS = """pageInfo { hasNextPage endCursor }
    nodes { __typename
      ... on CheckRun { name status conclusion startedAt checkSuite { app { databaseId } } }
      ... on StatusContext { context state createdAt } }"""
RUN_FIELDS = """nodes { checkRuns(first: 20, filterBy: {checkType: ALL}) { nodes {
      databaseId name status conclusion startedAt completedAt title summary detailsUrl } } }"""

PR_FRAGMENT = """
fragment P on PullRequest {
  id number createdAt isDraft isCrossRepository isInMergeQueue baseRefName headRefName headRefOid
  additions deletions authorAssociation
  author { __typename login }
  timelineItems(last: 100, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT, READY_FOR_REVIEW_EVENT, BASE_REF_CHANGED_EVENT, AUTOMATIC_BASE_CHANGE_SUCCEEDED_EVENT]) { nodes {
    __typename
    ... on HeadRefForcePushedEvent { createdAt afterCommit { oid } }
    ... on ReadyForReviewEvent { createdAt }
    ... on BaseRefChangedEvent { createdAt }
    ... on AutomaticBaseChangeSucceededEvent { createdAt }
  } }
  moves: timelineItems(last: 100, itemTypes: [BASE_REF_CHANGED_EVENT, AUTOMATIC_BASE_CHANGE_SUCCEEDED_EVENT]) { nodes {
    __typename ... on BaseRefChangedEvent { createdAt } ... on AutomaticBaseChangeSucceededEvent { createdAt }
  } }
  comments(last: 100) { COMMENTS }
  reviews(last: 100) { nodes { id author { __typename login } state submittedAt lastEditedAt body commit { oid } } }
  files(first: 100) { FILES }
  commits(last: 12) { totalCount nodes { commit {
    oid author { user { login } } signature { isValid wasSignedByGitHub } parents(first: 5) { nodes { oid } }
    coderabbit: checkSuites(first: 1, filterBy: {appId: 347564}) { RUNS }
    cubic: checkSuites(first: 1, filterBy: {appId: 1082092}) { RUNS }
  } } }
  head: commits(last: 1) { nodes { commit { oid
    checkSuites(first: 100) { nodes { createdAt } }
    status { context(name: "bot-review") { state description targetUrl } }
    statusCheckRollup { contexts(first: 100) { CHECKS } }
  } } }
}
""".replace("COMMENTS", COMMENT_FIELDS).replace("FILES", FILE_FIELDS).replace("RUNS", RUN_FIELDS).replace("CHECKS", CHECK_FIELDS)

COST = "rateLimit { cost remaining limit }"

# Where each commit of a release pull request came from. Asked for those alone.
ORIGINS = """
query($owner: String!, $name: String!, $number: Int!) {
  COST repository(owner: $owner, name: $name) { pullRequest(number: $number) { headRefOid
    commits(first: 100) { totalCount nodes { commit { oid parents(first: 5) { nodes { oid } }
      associatedPullRequests(first: 5) { nodes { number merged mergedAt baseRefName headRefOid mergeCommit { oid }
        commits(last: 1) { nodes { commit { oid status { context(name: "bot-review") { state createdAt targetUrl creator { login } } } } } } } }
    } } }
  } }
}
""".replace("COST", COST)

# Who edited one review. Asked only for one that was edited and holds the override.
EDITORS = """
query($id: ID!) {
  COST node(id: $id) { ... on PullRequestReview { userContentEdits(first: 100) { totalCount nodes { editor { login } } } } }
}
""".replace("COST", COST)

# What outside text (the name of a check, a branch, a login) keeps when the router repeats it.
UNSAFE = re.compile(r"[^\w .,:;()/#+=%'-]+")


def plain(text: str, limit: int = 300) -> str:
    """Text that cannot mention, format, link, or start a line: letters, digits and common
    punctuation. Every word the router writes anywhere goes through here."""
    text = " ".join(UNSAFE.sub(" ", text).split())
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def when(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


@dataclass
class Run:
    """A review bot's check run on one commit."""

    commit: str
    status: str
    conclusion: str
    title: str
    summary: str
    url: str
    started: datetime | None
    completed: datetime | None
    id: int = 0


@dataclass
class Comment:
    id: int
    author: str
    bot: bool
    association: str
    created: datetime
    edited: datetime | None
    editor: str
    body: str

    @property
    def changed(self) -> datetime:
        return self.edited or self.created


@dataclass
class Commit:
    oid: str
    parents: list[str]
    author: str
    signed: bool = False  # by GitHub itself, as every commit of Dependabot's is


@dataclass
class Origin:
    """A commit of a release pull request, and the pull requests whose merge made it that
    had `bot-review` success on their own head."""

    commit: Commit
    reviewed_in: list[int]


@dataclass
class Check:
    name: str
    app: int | None  # None for a commit status
    state: str  # "ok", "failed" or "running"
    at: datetime | None


@dataclass
class Review:
    """A person's review. `commit` is GitHub's own record of the head it was submitted on."""

    id: str
    author: str
    state: str
    at: datetime
    edited: bool
    body: str
    commit: str


@dataclass
class PullRequest:
    repo: str  # the bare name
    number: int
    head: str
    base: str
    head_ref: str
    default_branch: str
    draft: bool
    cross: bool  # from a fork
    in_queue: bool
    author: str
    author_bot: bool
    association: str
    lines: int  # added and removed, in all files
    pushed: datetime  # when the code to review last changed: a push, or a new base branch
    ready: datetime
    retargeted: datetime | None = None  # by hand; GitHub's own, after a merge, does not count
    base_since: datetime | None = None  # the last new base branch of either kind
    comments: list[Comment] = field(default_factory=list)
    all_comments: bool = True  # whether `comments` holds every one, or only the newest
    reviews: list[Review] = field(default_factory=list)  # by people
    reviewers: list[tuple[str, datetime]] = field(default_factory=list)  # bots that posted a review
    files: list[tuple[str, int]] = field(default_factory=list)  # every one, or none when they are too many to read
    renamed: bool = False  # whether a file has a new name: `files` holds that one alone
    commits: list[Commit] = field(default_factory=list)
    all_commits: bool = True  # whether `commits` holds every commit
    runs: dict[str, list[Run]] = field(default_factory=dict)  # by app login
    checks: list[Check] = field(default_factory=list)
    status: tuple[str, str] | None = None  # the `bot-review` status on the head
    status_for: str = ""  # its `stamp`

    @property
    def where(self) -> str:
        return f"{self.repo}#{self.number}"

    @property
    def trusted(self) -> bool:
        """Whether the author may push to the repository: the branch is in the repository
        itself, or GitHub calls the author a member or collaborator."""
        return not self.cross or self.association in ("OWNER", "MEMBER", "COLLABORATOR")


@dataclass
class QueueEntry:
    position: int
    number: int
    pr_head: str
    commit: str
    status: tuple[str, str] | None


@dataclass
class Repo:
    name: str
    default_branch: str
    required: list[tuple[str, int | None]]  # the default branch's required checks
    owners: list[str]  # users in CODEOWNERS, lower case
    coderabbit_ignores: Rules
    prs: list[PullRequest] = field(default_factory=list)
    recent: list[PullRequest] = field(default_factory=list)
    old_cubic_runs: list[Run] = field(default_factory=list)
    queue: list[QueueEntry] = field(default_factory=list)
    incomplete_from: int | None = None  # the first place in the queue that has no commit yet, or cannot be read
    heads: dict[int, str] = field(default_factory=dict)  # of every open pull request it decides on
    changed: dict[int, datetime] = field(default_factory=dict)  # and when each last changed
    queued: set[int] = field(default_factory=set)
    closed: dict[int, datetime] = field(default_factory=dict)  # changed in the last hours
    wanted: list[int] = field(default_factory=list)  # what this run reads in full, of `heads`
    wanted_recent: list[int] = field(default_factory=list)  # and of `closed`


@dataclass
class Snapshot:
    repos: list[Repo] = field(default_factory=list)
    cubic_ignores: Rules = field(default_factory=lambda: Rules([]))
    default_owners: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    requests: int = 0
    cost: int = 0
    remaining: int | None = None
    waiting: int = 0  # open pull requests that this run does not read
    turns: int = 1  # each of those is read within so many runs


def considered(base: str, draft: bool, default_branch: str) -> bool:
    return not draft and (base == default_branch or base.startswith("release/"))


def code_owners(text: str) -> list[str]:
    """Every user (never a team) that a CODEOWNERS file names, lower case."""
    users: set[str] = set()
    for line in text.splitlines():
        for token in line.split("#", 1)[0].split()[1:]:
            if token.startswith("@") and "/" not in token:
                users.add(token[1:].lower())
    return sorted(users)


def _nodes(block: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [n for n in (block or {}).get("nodes") or [] if n]


def _text(node: dict[str, Any] | None) -> str:
    return (node or {}).get("text") or ""


def _cursor(block: dict[str, Any], key: str = "endCursor") -> str:
    return re.sub(r"[^\w+/=:-]", "", block["pageInfo"].get(key) or "")


def parse_runs(commit: str, suites: dict[str, Any] | None) -> list[Run]:
    return [
        Run(commit=commit, status=r.get("status") or "", conclusion=r.get("conclusion") or "",
            title=r.get("title") or "", summary=r.get("summary") or "", url=r.get("detailsUrl") or "",
            started=when(r.get("startedAt")), completed=when(r.get("completedAt")), id=r.get("databaseId") or 0)
        for s in _nodes(suites) for r in _nodes(s.get("checkRuns"))
    ]


def parse_comments(nodes: Iterable[dict[str, Any]]) -> list[Comment]:
    out = []
    for c in nodes:
        author, created = c.get("author") or {}, when(c.get("createdAt"))
        if created is None:
            continue
        out.append(Comment(
            id=c.get("databaseId") or 0, author=author.get("login") or "ghost", bot=author.get("__typename") == "Bot",
            association=c.get("authorAssociation") or "NONE", created=created, edited=when(c.get("lastEditedAt")),
            editor=(c.get("editor") or {}).get("login") or "", body=c.get("body") or ""))
    return sorted(out, key=lambda c: c.created)


def parse_checks(nodes: Iterable[dict[str, Any]]) -> list[Check]:
    out = []
    for n in nodes:
        if n.get("__typename") == "StatusContext":
            state = {"SUCCESS": "ok", "PENDING": "running", "EXPECTED": "running"}.get(n.get("state") or "", "failed")
            out.append(Check(n.get("context") or "", None, state, when(n.get("createdAt"))))
            continue
        if n.get("status") != "COMPLETED":
            state = "running"
        else:
            state = "ok" if n.get("conclusion") in ("SUCCESS", "NEUTRAL", "SKIPPED") else "failed"
        app = ((n.get("checkSuite") or {}).get("app") or {}).get("databaseId")
        out.append(Check(n.get("name") or "", app or 0, state, when(n.get("startedAt"))))
    return out


def parse_pr(repo: str, default_branch: str, node: dict[str, Any], now: datetime) -> PullRequest:
    head = node["headRefOid"]
    head_commit = next((c["commit"] for c in _nodes(node.get("head")) if c["commit"]["oid"] == head), {})
    created = when(node.get("createdAt")) or now
    # The base changes once more on their own: a hundred later events would push them out.
    events = _nodes(node.get("timelineItems")) + _nodes(node.get("moves"))
    # When this head arrived: a force-push that made it, else its first check suite (GitHub
    # makes those on the push). A commit's own date is the author's word and is not used.
    forced = [t for e in events if e["__typename"] == "HeadRefForcePushedEvent"
              and (e.get("afterCommit") or {}).get("oid") == head and (t := when(e.get("createdAt")))]
    suites = [t for s in _nodes(head_commit.get("checkSuites")) if (t := when(s.get("createdAt")))]
    pushed = max(forced) if forced else min(suites) if suites else created
    # Another base branch is another change to review, on the same head.
    moved = [t for e in events if e["__typename"] == "BaseRefChangedEvent" and (t := when(e.get("createdAt")))]
    moved_by_github = [t for e in events if e["__typename"] == "AutomaticBaseChangeSucceededEvent" and (t := when(e.get("createdAt")))]
    pushed = max([pushed, *moved])
    readied = [t for e in events if e["__typename"] == "ReadyForReviewEvent" and (t := when(e.get("createdAt")))]
    author = node.get("author") or {}
    files = [(f["path"], (f.get("additions") or 0) + (f.get("deletions") or 0)) for f in _nodes(node.get("files"))]
    if ((node.get("files") or {}).get("totalCount") or 0) > len(files):
        files = []
    commits, runs = [], {CODERABBIT: [], CUBIC: []}
    for c in (x["commit"] for x in _nodes(node.get("commits"))):
        signature = c.get("signature") or {}
        commits.append(Commit(c["oid"], [p["oid"] for p in _nodes(c.get("parents"))],
                              (((c.get("author") or {}).get("user") or {}).get("login") or "").removesuffix("[bot]"),
                              signature.get("isValid") is True and signature.get("wasSignedByGitHub") is True))
        runs[CODERABBIT] += parse_runs(c["oid"], c.get("coderabbit"))
        runs[CUBIC] += parse_runs(c["oid"], c.get("cubic"))
    status = (head_commit.get("status") or {}).get("context")
    rollup = head_commit.get("statusCheckRollup") or {}
    return PullRequest(
        repo=repo, number=node["number"], head=head, base=node["baseRefName"], head_ref=node.get("headRefName") or "",
        default_branch=default_branch, draft=bool(node.get("isDraft")), cross=bool(node.get("isCrossRepository")),
        in_queue=bool(node.get("isInMergeQueue")), author=author.get("login") or "ghost",
        author_bot=author.get("__typename") == "Bot", association=node.get("authorAssociation") or "NONE",
        lines=(node.get("additions") or 0) + (node.get("deletions") or 0),
        pushed=pushed, ready=max([pushed, created, *readied]), retargeted=max(moved, default=None),
        base_since=max(moved + moved_by_github, default=None),
        comments=parse_comments(_nodes(node.get("comments"))),
        all_comments=not ((node.get("comments") or {}).get("pageInfo") or {}).get("hasPreviousPage"),
        reviews=[Review(r.get("id") or "", r["author"]["login"], r.get("state") or "", t, bool(r.get("lastEditedAt")),
                        r.get("body") or "", (r.get("commit") or {}).get("oid") or "")
                 for r in _nodes(node.get("reviews")) if (r.get("author") or {}).get("__typename") == "User" and (t := when(r.get("submittedAt")))],
        reviewers=[(r["author"]["login"], t) for r in _nodes(node.get("reviews"))
                   if (r.get("author") or {}).get("__typename") == "Bot" and (t := when(r.get("submittedAt")))],
        files=files, renamed=any(f.get("changeType") in ("RENAMED", "COPIED") for f in _nodes(node.get("files"))),
        commits=commits, all_commits=(node.get("commits") or {}).get("totalCount", len(commits)) <= len(commits),
        runs=runs, checks=parse_checks(_nodes(rollup.get("contexts"))),
        status=(status["state"].lower(), status.get("description") or "") if status else None,
        status_for=((status or {}).get("targetUrl") or "").partition("#")[2])


def stamp(prs: Iterable[tuple[int, str]]) -> str:
    """The pull requests and base branches a success is for. A status belongs to a commit,
    which others can share, so the router puts this at the end of the status's link."""
    return ",".join(f"{number}@{quote(base)}" for number, base in sorted(prs))


def parse_origins(node: dict[str, Any], head: str, account: str, history: Callable[[str, int], list[dict[str, Any]]]) -> list[Origin]:
    """Empty when there are too many commits to read at once, or the head has moved. What
    counts is the `bot-review` that was there at the merge: `account`, the router's, set it,
    for this pull request into this base branch. `history` lists a commit's statuses."""
    block = node["commits"]
    if node["headRefOid"] != head or block["totalCount"] > len(block["nodes"]):
        return []
    out = []
    for c in (x["commit"] for x in _nodes(block)):
        reviewed = []
        for p in _nodes(c.get("associatedPullRequests")):
            merged, sha = when(p.get("mergedAt")), p["headRefOid"]
            if not p.get("merged") or not merged or (p.get("mergeCommit") or {}).get("oid") != c["oid"]:
                continue
            mark = next(((x["commit"].get("status") or {}).get("context") or {} for x in _nodes(p.get("commits")) if x["commit"]["oid"] == sha), {})
            at = when(mark.get("createdAt"))
            if at and at > merged:  # replaced since, for another pull request
                # GitHub lists statuses newest first across all contexts.
                at, h = None, {}
                for page in range(1, MAX_PAGES + 1):
                    rows = history(sha, page)
                    old = [(t, row["id"], row) for row in rows if row.get("context") == CONTEXT
                           and (t := when(row.get("created_at"))) and t <= merged]
                    at, _, h = max(old, key=lambda x: x[:2], default=(None, 0, {}))
                    if at or len(rows) < 100:
                        break
                mark = {"state": (h.get("state") or "").upper(), "creator": h.get("creator"), "targetUrl": h.get("target_url")}
            names = (mark.get("targetUrl") or "").partition("#")[2].split(",")
            if at and mark.get("state") == "SUCCESS" and (mark.get("creator") or {}).get("login") == account and stamp([(p["number"], p["baseRefName"])]) in names:
                reviewed.append(p["number"])
        out.append(Origin(Commit(c["oid"], [p["oid"] for p in _nodes(c.get("parents"))], ""), reviewed))
    return out


def parse_repo(node: dict[str, Any], central_coderabbit: str, now: datetime) -> Repo:
    name = node["nameWithOwner"].split("/", 1)[1]
    branch = node["defaultBranchRef"]["name"]
    required = {(c["context"], c.get("integrationId")) for r in _nodes(node["defaultBranchRef"].get("rules"))
                if r["type"] == "REQUIRED_STATUS_CHECKS" for c in (r.get("parameters") or {}).get("requiredStatusChecks") or []}
    repo = Repo(name=name, default_branch=branch, required=sorted(required, key=lambda x: (x[0], x[1] or 0)),
                owners=code_owners(_text(node.get("owners"))),
                coderabbit_ignores=coderabbit_rules(central_coderabbit, _text(node.get("coderabbit"))))
    for p in _nodes(node["open"]):
        if considered(p["baseRefName"], p["isDraft"], branch):
            repo.heads[p["number"]], repo.changed[p["number"]] = p["headRefOid"], when(p.get("updatedAt")) or now
    for p in _nodes(node.get("closed")):
        if (at := when(p.get("updatedAt")) or now) >= now - RECENT:
            repo.closed[p["number"]] = at
        for c in (x["commit"] for x in _nodes(p.get("commits"))):
            repo.old_cubic_runs += parse_runs(c["oid"], c.get("cubic"))
    for e in _nodes((node.get("mergeQueue") or {}).get("entries")):
        pr, commit = e.get("pullRequest"), e.get("headCommit")
        repo.queued |= {pr["number"]} if pr else set()
        if not pr or not commit:
            place = e.get("position") or 0
            repo.incomplete_from = place if repo.incomplete_from is None else min(place, repo.incomplete_from)
            continue
        mark = (commit.get("status") or {}).get("context")
        repo.queue.append(QueueEntry(e.get("position") or 0, pr["number"], pr["headRefOid"], commit["oid"], (mark["state"].lower(), mark.get("description") or "") if mark else None))
    return repo


def with_same_head(repo: Repo, numbers: set[int]) -> list[int]:
    """These and every other one with the head of one of these, which share its status."""
    heads = {repo.heads[n] for n in numbers if n in repo.heads}
    return [n for n, head in repo.heads.items() if head in heads]


def choose(snap: Snapshot, run: int) -> None:
    """Which pull requests this run reads in full: all of them, up to MAX_FULL. When there
    are more: those in a merge queue, a part in turn, and the ones that changed last. The
    turn is the run's number and the pull request's, both modulo a power of two, so each
    comes up within `turns` runs, also while others open and close."""
    everything = [(r, n) for r in snap.repos for n in r.heads]
    closed = sorted(((at, r.name, n) for r in snap.repos for n, at in r.closed.items()), reverse=True)
    take = {(r.name, n) for r, n in everything}
    if len(everything) + len(closed) > MAX_FULL:
        closed = closed[:MAX_CLOSED]
        take = {(r.name, n) for r, n in everything if n in r.queued}
        rest = [(r, n) for r, n in everything if (r.name, n) not in take]
        while snap.turns < 1024 and max(Counter(n % snap.turns for _, n in rest).values(), default=0) > IN_TURN:
            snap.turns *= 2
        take |= {(r.name, n) for r, n in rest if n % snap.turns == run % snap.turns}
        newest = sorted((x for x in rest if (x[0].name, x[1]) not in take), key=lambda x: x[0].changed[x[1]], reverse=True)
        take |= {(r.name, n) for r, n in newest[:max(0, MAX_FULL - len(closed) - len(take))]}
    for r in snap.repos:
        r.wanted = with_same_head(r, {n for name, n in take if name == r.name})
        r.wanted_recent = [n for _, name, n in closed if name == r.name]
    snap.waiting = len(everything) - sum(len(r.wanted) for r in snap.repos)


class Reader:
    def __init__(self, api: Api, owner: str, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.api = api
        self.owner = owner
        self.now = now
        self.snap = Snapshot()
        self.lock = Lock()

    def _query(self, body: str) -> dict[str, Any]:
        data = self.api.graphql(body)
        limit = data.get("rateLimit") or {}
        with self.lock:
            self.snap.requests += 1
            self.snap.cost += limit.get("cost") or 0
            if limit.get("remaining") is not None:
                left = limit["remaining"]
                self.snap.remaining = left if self.snap.remaining is None else min(left, self.snap.remaining)
        return data

    def _each(self, keys: list[Any], size: int, body: Callable[[list[Any]], str],
              use: Callable[[Any, dict[str, Any]], None], label: Callable[[Any], str]) -> None:
        """Reads `keys` in batches, in parallel. A batch that fails is read again one key at
        a time, so one bad repository or pull request never hides the others."""
        def fetch(batch: list[Any]) -> list[tuple[Any, dict[str, Any] | None, str]]:
            try:
                data = self._query(body(batch))
                return [(k, data.get(f"k{i}"), "") for i, k in enumerate(batch)]
            except ApiError as e:
                if len(batch) == 1:
                    return [(batch[0], None, str(e))]
            return [r for k in batch for r in fetch([k])]

        batches = [keys[i:i + size] for i in range(0, len(keys), size)]
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for results in pool.map(fetch, batches):
                for key, node, error in results:
                    try:
                        if node is None:
                            raise ApiError(error or "not found")
                        use(key, node)
                    except (ApiError, KeyError, TypeError) as e:
                        self.snap.errors.append(f"{label(key)}: could not be read ({type(e).__name__}: {e})")

    def _rest(self, node: dict[str, Any], name: str, fields: str) -> None:
        """Appends the further pages of a pull request's connection to it, in place, as far
        as MAX_PAGES. What is left out shows: in `totalCount`, or in `pageInfo`. Comments
        are read from the newest back."""
        block = node[name]
        more, key, page = ("hasPreviousPage", "startCursor", "last: 100, before") if name == "comments" else (
            "hasNextPage", "endCursor", "first: 100, after")
        for _ in range(MAX_PAGES):
            if not block["pageInfo"][more]:
                return
            found = self._query(f'query {{ {COST} node(id: "{node["id"]}") {{ ... on PullRequest {{ '
                                f'{name}({page}: "{_cursor(block, key)}") {{ {fields} }} }} }} }}')["node"][name]
            block["nodes"] += found["nodes"]
            block["pageInfo"] = found["pageInfo"]

    def _all_open(self, name: str, node: dict[str, Any]) -> None:
        """The further pages of a repository's open pull requests, as far as MAX_OPEN_PAGES."""
        block = node["open"]
        for _ in range(MAX_OPEN_PAGES):
            if not block["pageInfo"]["hasNextPage"]:
                return
            found = self._query(f'query {{ {COST} repository(owner: "{self.owner}", name: "{name}") {{ pullRequests(states: OPEN, first: 100, '
                                f'orderBy: {{field: UPDATED_AT, direction: DESC}}, after: "{_cursor(block)}") {{ {OPEN_FIELDS} }} }} }}')
            block["nodes"] += found["repository"]["pullRequests"]["nodes"]
            block["pageInfo"] = found["repository"]["pullRequests"]["pageInfo"]
        if block["pageInfo"]["hasNextPage"]:
            self.snap.errors.append(f"{name}: more than {len(block['nodes'])} open pull requests; the ones changed longest ago are left out")

    def _complete(self, node: dict[str, Any]) -> None:
        self._rest(node, "comments", COMMENT_FIELDS)
        self._rest(node, "files", FILE_FIELDS)
        for c in _nodes(node.get("head")):
            contexts = ((c["commit"].get("statusCheckRollup") or {}).get("contexts"))
            for _ in range(MAX_PAGES):
                if not contexts or not contexts["pageInfo"]["hasNextPage"]:
                    break
                more = self._query(
                    f'query {{ {COST} node(id: "{node["id"]}") {{ ... on PullRequest {{ commits(last: 1) {{ nodes {{ commit {{ oid '
                    f'statusCheckRollup {{ contexts(first: 100, after: "{_cursor(contexts)}") {{ {CHECK_FIELDS} }} }} }} }} }} }} }} }}')
                commit = more["node"]["commits"]["nodes"][0]["commit"]
                if commit["oid"] != c["commit"]["oid"]:
                    raise ApiError("the head moved while it was read")
                contexts["nodes"] += commit["statusCheckRollup"]["contexts"]["nodes"]
                contexts["pageInfo"] = commit["statusCheckRollup"]["contexts"]["pageInfo"]

    def read(self, names: list[str], pick: Callable[[Snapshot], None]) -> Snapshot:
        """`pick` sets what is read in full, once the short lists are there."""
        snap, now = self.snap, self.now()
        data = self._query(
            f'query {{ {COST} '
            f'a: repository(owner: "{self.owner}", name: "coderabbit") {{ object(expression: "HEAD:.coderabbit.yaml") {{ ... on Blob {{ text }} }} }} '
            f'b: repository(owner: "{self.owner}", name: "cubic-config") {{ object(expression: "HEAD:cubic.yaml") {{ ... on Blob {{ text }} }} }} '
            f'c: repository(owner: "{self.owner}", name: ".github") {{ object(expression: "HEAD:.github/CODEOWNERS") {{ ... on Blob {{ text }} }} }} }}')
        central = _text((data.get("a") or {}).get("object"))
        snap.cubic_ignores = cubic_rules(_text((data.get("b") or {}).get("object")))
        snap.default_owners = code_owners(_text((data.get("c") or {}).get("object")))
        found: dict[str, Repo] = {}

        def use_repo(name: str, node: dict[str, Any]) -> None:
            self._all_open(name, node)
            found[name] = parse_repo(node, central, now)

        self._each(names, REPOS_PER_QUERY,
                   lambda batch: REPO_FRAGMENT + f"query {{ {COST} " + " ".join(
                       f'k{i}: repository(owner: "{self.owner}", name: "{n}") {{ ...R }}' for i, n in enumerate(batch)) + " }",
                   use_repo, str)
        snap.repos = [found[n] for n in names if n in found]
        pick(snap)

        def use(key: tuple[str, int, bool], node: dict[str, Any]) -> None:
            name, _, is_open = key
            pr = node["pullRequest"]
            self._complete(pr)
            parsed = parse_pr(name, found[name].default_branch, pr, now)
            (found[name].prs if is_open else found[name].recent).append(parsed)

        keys = [(r.name, n, True) for r in snap.repos for n in r.wanted]
        keys += [(r.name, n, False) for r in snap.repos for n in r.wanted_recent]
        self._each(keys, PRS_PER_QUERY,
                   lambda batch: PR_FRAGMENT + f"query {{ {COST} " + " ".join(
                       f'k{i}: repository(owner: "{self.owner}", name: "{n}") {{ pullRequest(number: {num}) {{ ...P }} }}'
                       for i, (n, num, _) in enumerate(batch)) + " }",
                   use, lambda k: f"{k[0]}#{k[1]}")
        return snap
