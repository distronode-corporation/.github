"""The `requeue` module: put a pull request back in the merge queue after a removal that
was not its own fault, once per head commit, and say so once when it was.

For each open pull request whose latest removal from the queue is newer than its latest
add (so the removal is why it is out), by the removal's reason:

- `checks_timed_out`, or `failed_checks` where every check that failed before the removal
  was a GitHub Actions job cancelled before a runner ran any step of it (capacity): it is
  re-queued ONCE per head commit, and only when a code owner's latest review is an
  approval submitted after the head commit was pushed. Otherwise it gets the label
  `needs-reapproval` and one comment saying why.
- `failed_checks` with any real failure: the label `queue-failed` and ONE comment naming
  the failed checks with links to their logs.
- A second timeout or capacity removal at a commit it already re-queued: no re-queue; the
  same one-time notice as a real failure.
- Any other reason (`manual`, `merged`, a merge conflict, ...): nothing.

State lives in the watcher's own comments, as a hidden marker per action and head commit
(`<!-- queue-watcher:requeued sha=<40 hex> -->`), so every action is taken once per commit
and a new push starts over. Only the App's own comments count, so nobody can switch an
action off by pasting a marker.

A re-queue is planned here and sent by the workflow's `requeue` job (enqueue.py), after
the `requeued` marker is written. A re-queue counts as done once the pull request was
added to the queue after its marker; a marker with no add after it (the `requeue` job
failed, or GitHub refused) is tried again at the next run, with the same checks and no
new comment, until the marker is RETRY_MINUTES old. Then the pull request gets the label
`queue-failed` and one comment saying so, loses `needs-reapproval` if it has it, and
nothing more happens at that commit. The marker's own age is the limit, so no try has
to be counted or written down.

Two runs never overlap (the workflow's `concurrency` group), which is what keeps a
comment from being posted twice: GitHub has no "comment once". Before the notice that
ends the retries, the App's comments are read again all the same.

When the head commit was pushed: the review's `commit` field is not used, because after a
force-push the API can report an approval of an older head against the new one. The push
time is the latest of (a) the head commit's committer date, (b) every force-push event
whose new head is this commit, and (c) the earliest check suite on the commit (created by
the push). With neither (b) nor (c) the push time is unknown and the approval does not
count.

Who counts as a code owner: every user named in the base branch's CODEOWNERS (the
`.github/`, root and `docs/` locations, in GitHub's order). A team entry cannot be
expanded with this App's permissions, so a team member's approval does not count; and a
repository with no CODEOWNERS user entry counts anyone with write access. The author's
own review never counts, and only a review whose author GitHub calls a `User` does: not
a bot's, a deleted account's or any other type's.
"""

from __future__ import annotations

import base64
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from queue_watcher import MAX_PAGES, Actions, Api, ApiError, PullRequest, QueueEvent, Repo, get_pages

RETRYABLE_REASONS = {"checks_timed_out"}
WATCHED_REASONS = {"checks_timed_out", "failed_checks"}
FAILED = {"failure", "cancelled", "timed_out", "startup_failure", "action_required"}
# How long a re-queue that never landed is planned again: about six tries at a run every
# 5 minutes. A refused try fails its run, so this stays well below the hour without a
# successful run after which the self-check reports the watcher itself.
RETRY_MINUTES = 30
CODEOWNERS_PATHS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")

LABEL_FAILED = ("queue-failed", "d73a4a", "The merge queue removed this pull request for a failed check")
LABEL_REAPPROVE = ("needs-reapproval", "fbca04", "Re-queue held: approve again after the last push")

MARKER = re.compile(r"<!-- queue-watcher:([a-z-]+) sha=([0-9a-f]{40}) -->")

REVIEWS_QUERY = """
query($id: ID!, $before: String) {
  node(id: $id) {
    ... on PullRequest {
      reviews(last: 100, before: $before) {
        pageInfo { hasPreviousPage startCursor }
        nodes { state submittedAt author { login __typename } }
      }
    }
  }
}
"""

DETAIL_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on PullRequest {
      headRefOid
      reviews(last: 100) {
        pageInfo { hasPreviousPage startCursor }
        nodes { state submittedAt author { login __typename } }
      }
      timelineItems(last: 100, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) {
        nodes { ... on HeadRefForcePushedEvent { createdAt afterCommit { oid } } }
      }
      commits(last: 1) {
        nodes { commit { oid committedDate checkSuites(first: 100) { nodes { createdAt } } } }
      }
    }
  }
}
"""


def marker(kind: str, sha: str) -> str:
    return f"<!-- queue-watcher:{kind} sha={sha} -->"


@dataclass
class Failure:
    name: str
    url: str


@dataclass
class Verdict:
    kind: str  # "timeout", "capacity" or "failure"
    failures: list[Failure]
    note: str = ""


@dataclass
class Detail:
    head: str
    pushed_at: str | None
    reviews: list[dict[str, Any]]


def read_detail(api: Api, pr: PullRequest) -> Detail:
    node = api.graphql(DETAIL_QUERY, {"id": pr.id}).get("node") or {}
    if "headRefOid" not in node:
        raise ApiError(f"#{pr.number}: pull request vanished while it was read")
    head = node["headRefOid"]
    candidates: list[str] = []
    strong = False
    for c in (node.get("commits") or {}).get("nodes") or []:
        commit = c.get("commit") or {}
        if commit.get("oid") != head:
            continue
        if commit.get("committedDate"):
            candidates.append(commit["committedDate"])
        suites = [s["createdAt"] for s in (commit.get("checkSuites") or {}).get("nodes") or [] if s.get("createdAt")]
        if suites:
            candidates.append(min(suites))
            strong = True
    for ev in (node.get("timelineItems") or {}).get("nodes") or []:
        if ((ev.get("afterCommit") or {}).get("oid")) == head and ev.get("createdAt"):
            candidates.append(ev["createdAt"])
            strong = True
    pushed = max(candidates) if strong and candidates else None
    block = node.get("reviews") or {}
    reviews = list(block.get("nodes") or [])
    # Review bots write many reviews; an approval can sit behind more than 100 of them.
    for _ in range(MAX_PAGES):
        info = block.get("pageInfo") or {}
        if not info.get("hasPreviousPage"):
            return Detail(head=head, pushed_at=pushed, reviews=reviews)
        block = ((api.graphql(REVIEWS_QUERY, {"id": pr.id, "before": info.get("startCursor")})
                  .get("node") or {}).get("reviews") or {})
        reviews = list(block.get("nodes") or []) + reviews
    raise ApiError(f"#{pr.number}: too many pages of reviews")


def codeowner_users(api: Api, repo: str, base: str) -> list[str] | None:
    """Lower-cased user logins named in CODEOWNERS, or None when the repository has no
    CODEOWNERS file."""
    for path in CODEOWNERS_PATHS:
        try:
            data = api.get(f"/repos/{repo}/contents/{path}?ref={urllib.parse.quote(base, safe='')}")
        except ApiError as e:
            if "HTTP 404" in str(e):
                continue
            raise
        text = base64.b64decode((data or {}).get("content") or "").decode("utf-8", "replace")
        users: set[str] = set()
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            for token in line.split()[1:]:
                if token.startswith("@") and "/" not in token:
                    users.add(token[1:].lower())
        return sorted(users)
    return None


def can_write(api: Api, repo: str, login: str) -> bool:
    try:
        data = api.get(f"/repos/{repo}/collaborators/{urllib.parse.quote(login, safe='')}/permission") or {}
    except ApiError as e:
        if "HTTP 404" in str(e):
            return False
        raise
    return data.get("permission") in ("admin", "write") or data.get("role_name") in ("admin", "maintain", "write")


def approved_after_push(api: Api, repo: str, pr: PullRequest, detail: Detail) -> tuple[bool, str]:
    if detail.pushed_at is None:
        return False, "the time of the last push could not be established"
    latest: dict[str, dict[str, Any]] = {}
    for r in detail.reviews:
        author = r.get("author") or {}
        login = author.get("login") or ""
        if r.get("state") not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") or not r.get("submittedAt"):
            continue
        # By type, never by name: GraphQL gives an app bot's bare slug, without the
        # `[bot]` REST adds. A deleted account, or a type this does not know, is no User.
        if author.get("__typename") != "User" or not login or login == pr.author:
            continue
        if login not in latest or r["submittedAt"] > latest[login]["submittedAt"]:
            latest[login] = r
    owners = codeowner_users(api, repo, pr.base)
    for login, r in sorted(latest.items()):
        if r["state"] != "APPROVED" or r["submittedAt"] <= detail.pushed_at:
            continue
        if owners:
            if login.lower() in owners:
                return True, f"approved by @{login} after the last push"
        elif can_write(api, repo, login):
            return True, f"approved by @{login} after the last push"
    return False, "no code owner approved after the last push"


def _job_ran(job: dict[str, Any]) -> bool:
    """Whether any step of the job started. A runner can be assigned and the job still be
    cancelled before its first step; that is capacity too."""
    return any(s.get("started_at") or s.get("conclusion") in ("success", "failure")
               for s in job.get("steps") or [])


def classify(api: Api, repo: Repo, pr: PullRequest, removed: QueueEvent) -> Verdict:
    """Why a `failed_checks` removal happened. Only what had failed by the time of the
    removal counts: jobs still running then are cancelled by the removal itself."""
    added = pr.last("added")
    since = added.at if added else removed.at
    prefix = f"gh-readonly-queue/{pr.base}/pr-{pr.number}-"
    created = urllib.parse.quote(f">={since}", safe="")
    runs = [
        r for r in get_pages(api, f"/repos/{repo.name}/actions/runs?event=merge_group&created={created}", "workflow_runs")
        if (r.get("head_branch") or "").startswith(prefix) and since <= (r.get("created_at") or "") <= removed.at
    ]
    if not runs:
        return Verdict("failure", [], "no merge-queue workflow run was found for this entry")
    # The entry's last merge group: an earlier group of the same entry was rebuilt and
    # its runs cancelled, which is not why the entry left.
    group = max(runs, key=lambda r: r.get("created_at") or "")["head_sha"]
    real: list[Failure] = []
    capacity: list[Failure] = []
    for r in (x for x in runs if x["head_sha"] == group):
        # Every attempt: a re-run after the removal must not hide what failed before it.
        jobs = get_pages(api, f"/repos/{repo.name}/actions/runs/{r['id']}/jobs?filter=all", "jobs")
        if not jobs and r.get("conclusion") in FAILED:
            real.append(Failure(r.get("name") or "workflow", r.get("html_url") or ""))
        for j in jobs:
            if j.get("conclusion") not in FAILED or (j.get("completed_at") or "9") > removed.at:
                continue
            f = Failure(j.get("name") or "job", j.get("html_url") or "")
            if j.get("conclusion") == "cancelled" and not _job_ran(j):
                capacity.append(f)
            else:
                real.append(f)
    for c in get_pages(api, f"/repos/{repo.name}/commits/{group}/check-runs?filter=all", "check_runs"):
        if ((c.get("app") or {}).get("slug")) == "github-actions":
            continue  # the jobs above, read with their steps
        if c.get("conclusion") in FAILED and (c.get("completed_at") or "9") <= removed.at:
            real.append(Failure(c.get("name") or "check", c.get("details_url") or c.get("html_url") or ""))
    if real:
        return Verdict("failure", real)
    if capacity:
        return Verdict("capacity", capacity)
    return Verdict("failure", [], "no failed check run was found; a required commit status may have failed")


def my_markers(api: Api, repo: str, number: int, bot: str) -> dict[tuple[str, str], str]:
    """(kind, sha) of each marker in the App's own comments, with the time of the latest
    comment that carries it."""
    found: dict[tuple[str, str], str] = {}
    for c in get_pages(api, f"/repos/{repo}/issues/{number}/comments"):
        login = ((c.get("user") or {}).get("login") or "")
        if bot and login != bot:
            continue
        at = c.get("created_at") or ""
        for m in MARKER.findall(c.get("body") or ""):
            found[m] = max(found.get(m, ""), at)
    return found


def _md(text: str) -> str:
    return re.sub(r"([\\`*_\[\]<>|])", r"\\\1", " ".join(text.split()))


def failure_comment(sha: str, reason: str, verdict: Verdict, repeat: bool) -> str:
    lines = [marker("failed", sha)]
    if repeat:
        lines.append(
            f"The merge queue removed this pull request again (`{reason}`, {verdict.kind}) at `{sha[:12]}`, "
            "after the watcher had already re-queued it once at this commit. It is not re-queued again."
        )
    else:
        lines.append(f"The merge queue removed this pull request (`{reason}`) at `{sha[:12]}`.")
    if verdict.failures:
        lines += ["", "Failed before the removal:", ""]
        lines += [f"- [{_md(f.name)}]({f.url})" if f.url.startswith("https://") else f"- {_md(f.name)}" for f in verdict.failures]
    if verdict.note:
        lines += ["", verdict.note[:1].upper() + verdict.note[1:] + "."]
    lines += ["", "Fix it and push, or re-run the checks and add it to the queue again."]
    return "\n".join(lines)


def not_back_comment(sha: str, reason: str, verdict: Verdict) -> str:
    return "\n".join([
        marker("failed", sha),
        f"The merge queue removed this pull request (`{reason}`, {verdict.kind}) at `{sha[:12]}`. The watcher "
        f"planned to put it back, but it was not back in the queue after {RETRY_MINUTES} minutes: GitHub did not "
        "accept or confirm the add in that time. The watcher has stopped at this commit.",
        "",
        "The watcher does not know why. Possible reasons: a conflict with the base branch, a branch rule the pull "
        "request does not meet, or a temporary failure. Push a fix if it needs one, or add it to the queue by hand. "
        "A new approval does not start the tries again.",
    ])


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def retries_over(since: str) -> bool:
    """Whether a re-queue planned at `since` has had its RETRY_MINUTES. A time that cannot
    be read counts as over: better one notice than retries without an end."""
    try:
        return utc_now() - datetime.fromisoformat(since) >= timedelta(minutes=RETRY_MINUTES)
    except (ValueError, TypeError):
        return True


class Requeue:
    name = "requeue"

    def run(self, api: Api, repo: Repo, act: Actions, bot: str, out: Callable[[str], None]) -> None:
        for pr in repo.prs:
            removed = pr.dequeued()
            where = f"{repo.name}#{pr.number}"
            if pr.in_queue:
                if removed and removed.reason in WATCHED_REASONS:
                    out(f"{where}: in the queue already; nothing to do")
                continue
            if removed is None or removed.reason not in WATCHED_REASONS or pr.draft:
                continue
            self.handle(api, repo, pr, removed, act, bot, out)

    def handle(self, api: Api, repo: Repo, pr: PullRequest, removed: QueueEvent, act: Actions, bot: str,
               out: Callable[[str], None]) -> None:
        where = f"{repo.name}#{pr.number}"
        sha = pr.head
        marks = my_markers(api, repo.name, pr.number, bot)
        if ("failed", sha) in marks:
            return  # the final word at this commit is said; nothing more to read
        detail = read_detail(api, pr)
        if detail.head != pr.head:
            out(f"{where}: the head moved while it was read; the next run looks again")
            return
        if detail.pushed_at and detail.pushed_at > removed.at:
            out(f"{where}: pushed after the removal; a new head goes through review and the queue again")
            return
        if removed.reason in RETRYABLE_REASONS:
            verdict = Verdict("timeout", [])
        else:
            verdict = classify(api, repo, pr, removed)
        out(f"{where}: removed ({removed.reason}) at {removed.at}, {verdict.kind}")
        # A re-queue planned at this commit landed if the pull request was added to the
        # queue after its marker (or in the same second: the add before the marker came
        # before the removal, so it is always strictly older); one that never landed is
        # tried again below, for RETRY_MINUTES.
        requeued_at = marks.get(("requeued", sha))
        added = pr.last("added")
        landed = requeued_at is not None and added is not None and added.at >= requeued_at
        if verdict.kind == "failure" or landed:
            repeat = verdict.kind != "failure"
            act.label(repo.name, pr.number, *LABEL_FAILED)
            act.comment(repo.name, pr.number, failure_comment(sha, removed.reason, verdict, repeat))
            return
        if requeued_at is not None and retries_over(requeued_at):
            if ("failed", sha) in my_markers(api, repo.name, pr.number, bot):
                out(f"{where}: another run has just said why the re-queue stopped")
                return
            act.label(repo.name, pr.number, *LABEL_FAILED)
            # An approval changes nothing now. Before the comment, whose marker is the
            # last word at this commit: a write that fails here is repeated next run.
            if LABEL_REAPPROVE[0] in pr.labels:
                act.unlabel(repo.name, pr.number, LABEL_REAPPROVE[0])
            act.comment(repo.name, pr.number, not_back_comment(sha, removed.reason, verdict))
            return
        ok, why = approved_after_push(api, repo.name, pr, detail)
        if not ok:
            if ("reapproval", sha) in marks:
                out(f"{where}: still waiting for a new approval at {sha[:12]}")
                return
            act.label(repo.name, pr.number, *LABEL_REAPPROVE)
            act.comment(repo.name, pr.number, "\n".join([
                marker("reapproval", sha),
                f"The merge queue removed this pull request (`{removed.reason}`, {verdict.kind}) at `{sha[:12]}`. "
                f"The watcher would put it back once, but {why}. A code owner's approval after the last push "
                "lets the next run re-queue it.",
            ]))
            return
        if act.plan_full():
            out(f"{where}: re-queue limit for this run reached; the next run carries on")
            return
        # The marker goes first, so a re-queue is never left unrecorded (which could let
        # the same commit be re-queued twice). The `requeue` job then sends it.
        if requeued_at is None:
            act.comment(repo.name, pr.number, "\n".join([
                marker("requeued", sha),
                f"Re-queued once: the merge queue removed this pull request (`{removed.reason}`, {verdict.kind}) "
                f"at `{sha[:12]}`, which was {why}. A second removal of this kind at this commit is not re-queued.",
            ]))
        else:
            out(f"{where}: the re-queue planned at {requeued_at} never landed; planning it again")
        act.enqueue(repo.name, pr)
        if LABEL_REAPPROVE[0] in pr.labels:
            act.unlabel(repo.name, pr.number, LABEL_REAPPROVE[0])
