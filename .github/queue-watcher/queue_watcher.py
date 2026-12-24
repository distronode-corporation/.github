#!/usr/bin/env python3
"""The organization's merge queue watcher.

    python3 queue_watcher.py

Called every 5 minutes by `.github/workflows/queue-watcher.yml`, with an installation
token of the queue watcher GitHub App (GH_TOKEN), scoped by the workflow to the
repositories in repos.txt. It finds those whose default branch has an active merge queue
rule, reads each open pull request once, and hands the repository to each enabled module.
A module decides what to do and asks an `Actions` object to do it; in dry-run mode that
object logs the intended action and changes nothing.

This token cannot put a pull request in a merge queue (no Merge queues or Contents
write). A re-queue is only planned here: the plan goes to the step output `requeue`, and
the workflow's `requeue` job mints a second token per pull request, scoped to its one
repository, and runs enqueue.py, which makes the one mutation and nothing else.

Modules (MODULES below). Each one has its own enable and dry-run switch:

    QUEUE_WATCHER_MODULES   comma-separated modules to run (default: `requeue`)
    QUEUE_WATCHER_DRY_RUN   comma-separated modules that only log, or `all`, or empty

- `requeue`: a pull request the queue removed for a timeout, or for a check that GitHub
  cancelled before any runner picked it up (capacity), is put back once per head commit,
  if a code owner approved it after its last push. Anything else that failed, and a
  re-queue GitHub keeps refusing, gets one notice. See requeue.py.

Hard limits, for every module and every version: the watcher never approves, merges,
pushes, creates a ref, tag or release, edits code or files, or touches a secret. The App's permissions are the second
line of that: see README.md.

Exit status: 0 when every repository was read and every action succeeded (or was only
logged), 1 otherwise. A failure in one repository never stops the others.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

API = "https://api.github.com"
MAX_PAGES = 20
# Seconds of work per run. The job's timeout is 5 minutes and the schedule is every 5;
# a run that runs out stops cleanly and the next one carries on.
TIME_BUDGET = 200.0
# Re-queues planned per run (each is one leg of the `requeue` job's matrix); the rest
# wait for the next run.
MAX_REQUEUES = 20

OPEN_PRS_QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 50, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id
        number
        isDraft
        isInMergeQueue
        headRefOid
        baseRefName
        author { login }
        labels(first: 50) { nodes { name } }
        timelineItems(last: 50, itemTypes: [ADDED_TO_MERGE_QUEUE_EVENT, REMOVED_FROM_MERGE_QUEUE_EVENT]) {
          nodes {
            __typename
            ... on AddedToMergeQueueEvent { createdAt }
            ... on RemovedFromMergeQueueEvent { createdAt reason }
          }
        }
      }
    }
  }
}
"""


class ApiError(Exception):
    pass


class Api(Protocol):
    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]: ...
    def get(self, path: str) -> Any: ...
    def post(self, path: str, body: dict[str, Any]) -> Any: ...
    def delete(self, path: str) -> Any: ...


class Http:
    """GitHub's REST and GraphQL APIs over urllib. The token never leaves the header."""

    def __init__(self, token: str, base: str = API) -> None:
        self.token = token
        self.base = base

    def _request(self, method: str, path: str, body: dict[str, Any] | None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("Content-Type", "application/json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "queue-watcher")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as e:
            raise ApiError(f"{method} {path.split('?')[0]}: HTTP {e.code}") from None
        except (urllib.error.URLError, http.client.HTTPException, ValueError, TimeoutError, OSError) as e:
            raise ApiError(f"{method} {path.split('?')[0]}: {type(e).__name__}") from None

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        result = self._request("POST", "/graphql", {"query": query, "variables": variables})
        if not isinstance(result, dict):
            raise ApiError("POST /graphql: not a JSON object")
        if result.get("errors"):
            # GitHub's own error types and messages (FORBIDDEN, UNPROCESSABLE, ...): they
            # say why a mutation was refused, and hold no secret.
            parts = [f"{e.get('type', '')}: {e.get('message', '')}" for e in result["errors"] if isinstance(e, dict)]
            raise ApiError("POST /graphql: " + "; ".join(parts)[:300])
        if not isinstance(result.get("data"), dict):
            raise ApiError("POST /graphql: no data")
        return result["data"]

    def get(self, path: str) -> Any:
        return self._request("GET", path, None)

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self._request("POST", path, body)

    def delete(self, path: str) -> Any:
        return self._request("DELETE", path, None)


def get_pages(api: Api, path: str, key: str | None = None) -> list[Any]:
    """Every item of a paginated REST list. `key` names the list inside an object
    response (`workflow_runs`, `jobs`, `check_runs`, `repositories`)."""
    sep = "&" if "?" in path else "?"
    items: list[Any] = []
    for page in range(1, MAX_PAGES + 1):
        data = api.get(f"{path}{sep}per_page=100&page={page}")
        batch = (data or {}).get(key) if key else data
        if not isinstance(batch, list):
            raise ApiError(f"GET {path.split('?')[0]}: unexpected response")
        items += batch
        if len(batch) < 100:
            return items
    raise ApiError(f"GET {path.split('?')[0]}: too many pages")


@dataclass
class QueueEvent:
    kind: str  # "added" or "removed"
    at: str  # ISO 8601, UTC; these compare correctly as strings
    reason: str = ""


@dataclass
class PullRequest:
    id: str
    number: int
    draft: bool
    in_queue: bool
    head: str
    base: str
    author: str
    events: list[QueueEvent]
    labels: set[str] = field(default_factory=set)

    def last(self, kind: str) -> QueueEvent | None:
        found = [e for e in self.events if e.kind == kind]
        return max(found, key=lambda e: e.at) if found else None

    def dequeued(self) -> QueueEvent | None:
        """The latest removal from the queue, when it is newer than the latest add (so
        the pull request is out of the queue because of it), else None."""
        removed, added = self.last("removed"), self.last("added")
        if removed is None or (added is not None and added.at > removed.at):
            return None
        return removed


def parse_pr(node: dict[str, Any]) -> PullRequest:
    events = []
    for ev in (node.get("timelineItems") or {}).get("nodes") or []:
        if ev.get("__typename") == "AddedToMergeQueueEvent":
            events.append(QueueEvent("added", ev["createdAt"]))
        elif ev.get("__typename") == "RemovedFromMergeQueueEvent":
            events.append(QueueEvent("removed", ev["createdAt"], ev.get("reason") or ""))
    return PullRequest(
        id=node["id"],
        number=node["number"],
        draft=bool(node.get("isDraft")),
        in_queue=bool(node.get("isInMergeQueue")),
        head=node["headRefOid"],
        base=node["baseRefName"],
        author=((node.get("author") or {}).get("login") or "ghost"),
        events=events,
        labels={lab["name"] for lab in (node.get("labels") or {}).get("nodes") or [] if lab.get("name")},
    )


def open_prs(api: Api, repo: str) -> list[PullRequest]:
    owner, name = repo.split("/", 1)
    after: str | None = None
    prs: list[PullRequest] = []
    for _ in range(MAX_PAGES):
        data = api.graphql(OPEN_PRS_QUERY, {"owner": owner, "name": name, "after": after})
        block = (data.get("repository") or {}).get("pullRequests")
        if block is None:
            raise ApiError(f"{repo}: repository not found")
        prs += [parse_pr(n) for n in block["nodes"]]
        if not block["pageInfo"]["hasNextPage"]:
            return prs
        after = block["pageInfo"]["endCursor"]
    raise ApiError(f"{repo}: too many pages of open pull requests")


REPO_LIST = os.path.join(os.path.dirname(os.path.abspath(__file__)), "repos.txt")


def load_repo_list(path: str = REPO_LIST) -> list[str]:
    """The names in repos.txt: one per line, `#` comments and blank lines ignored."""
    with open(path, encoding="utf-8") as f:
        return [line.split("#", 1)[0].strip() for line in f if line.split("#", 1)[0].strip()]


def has_merge_queue(api: Api, full: str, branch: str) -> bool:
    """The rules endpoint returns the rules that apply to a branch from every active
    ruleset (repository and organization); it needs only the Metadata permission."""
    rules = api.get(f"/repos/{full}/rules/branches/{urllib.parse.quote(branch, safe='')}") or []
    return any(isinstance(x, dict) and x.get("type") == "merge_queue" for x in rules)


def queue_repos(api: Api, out: Callable[[str], None],
                expected: list[str] | None = None) -> tuple[list[tuple[str, str]], int]:
    """(full name, default branch) of every repository the token reaches (the workflow
    scopes it to repos.txt) whose default branch has an active merge_queue rule, and the
    number of repositories whose rules could not be read (the run then fails, so a
    repository never drops out silently). A name in `expected` that is not among them
    gets a warning."""
    found = []
    errors = 0
    for r in get_pages(api, "/installation/repositories", "repositories"):
        if r.get("archived") or r.get("disabled"):
            continue
        full, branch = r["full_name"], r.get("default_branch") or "main"
        try:
            if has_merge_queue(api, full, branch):
                found.append((full, branch))
        except ApiError as e:
            errors += 1
            out(f"::error::{full}: could not read the branch rules ({e}); skipped this run")
    names = {full.split("/", 1)[1] for full, _ in found}
    for name in expected or []:
        if name not in names:
            out(f"::warning::{name} is in repos.txt but has no merge queue the App can see "
                "(not installed there, archived, or no merge_queue rule)")
    return found, errors


class Actions:
    """Every write a module makes goes through here. In dry-run mode each one is logged
    as `[dry-run] would ...` and nothing is sent. The set of methods is the set of things
    the watcher can ever do: comment, add or remove a label, and plan a re-queue (which
    the workflow's `requeue` job carries out with its own token; see enqueue.py).

    A re-queue decided in dry-run mode goes to `would`, never to `plan`: only `plan`
    reaches the `requeue` job. Both count toward the per-run cap and the one-entry-per-head
    rule, so a dry run reports exactly what a live run would plan."""

    def __init__(self, api: Api, module: str, dry_run: bool, out: Callable[[str], None],
                 plan: list[dict[str, Any]] | None = None,
                 would: list[dict[str, Any]] | None = None) -> None:
        self.api = api
        self.module = module
        self.dry_run = dry_run
        self.out = out
        self.log: list[str] = []
        self.plan: list[dict[str, Any]] = plan if plan is not None else []
        self.would: list[dict[str, Any]] = would if would is not None else []
        self._labels_ready: set[tuple[str, str]] = set()

    def _say(self, text: str) -> bool:
        line = f"[{self.module}]{' [dry-run] would' if self.dry_run else ''} {text}"
        self.log.append(line)
        self.out(line)
        return not self.dry_run

    def comment(self, repo: str, number: int, body: str) -> int | None:
        """Returns the new comment's id (None in dry-run mode)."""
        text = next((x for x in body.splitlines() if x.strip() and not x.startswith("<!--")), "")
        if self._say(f"comment on {repo}#{number}: {text[:120]}"):
            return (self.api.post(f"/repos/{repo}/issues/{number}/comments", {"body": body}) or {}).get("id")
        return None

    def label(self, repo: str, number: int, name: str, color: str, description: str) -> None:
        if not self._say(f"label {repo}#{number} `{name}`"):
            return
        if (repo, name) not in self._labels_ready:
            try:
                self.api.post(f"/repos/{repo}/labels", {"name": name, "color": color, "description": description})
            except ApiError as e:
                if "HTTP 422" not in str(e):  # 422: the label exists already
                    raise
            self._labels_ready.add((repo, name))
        self.api.post(f"/repos/{repo}/issues/{number}/labels", {"labels": [name]})

    def unlabel(self, repo: str, number: int, name: str) -> None:
        if self._say(f"remove label `{name}` from {repo}#{number}"):
            try:
                self.api.delete(f"/repos/{repo}/issues/{number}/labels/{urllib.parse.quote(name, safe='')}")
            except ApiError as e:
                if "HTTP 404" not in str(e):  # 404: the label is not on it
                    raise

    def plan_full(self) -> bool:
        return len(self.plan) + len(self.would) >= MAX_REQUEUES

    def enqueue(self, repo: str, pr: PullRequest) -> None:
        """Plans the re-queue; nothing is sent from here. The `requeue` job sends it with
        the head read here (expectedHeadOid), so a push in between is never queued."""
        if any(e["id"] == pr.id and e["head"] == pr.head for e in self.plan + self.would):
            return  # one matrix leg, and one write token, per pull request and head
        entry = {"repo": repo.split("/", 1)[1], "number": pr.number, "id": pr.id, "head": pr.head}
        if self._say(f"re-enqueue {repo}#{pr.number} at {pr.head[:12]}"):
            self.plan.append(entry)
        else:
            self.would.append(entry)  # reported, never sent


# Sent only by enqueue.py, with the per-repository token of the `requeue` job.
ENQUEUE_MUTATION = """
mutation($id: ID!, $head: GitObjectID!) {
  enqueuePullRequest(input: {pullRequestId: $id, expectedHeadOid: $head}) {
    mergeQueueEntry { id }
  }
}
"""


@dataclass
class Repo:
    name: str
    default_branch: str
    prs: list[PullRequest]


class Module(Protocol):
    name: str

    def run(self, api: Api, repo: Repo, act: Actions, bot: str, out: Callable[[str], None]) -> None: ...


def _registry() -> dict[str, Callable[[], Module]]:
    # Imported here so each module file stays importable on its own in tests. A v2 module
    # (re-run a capacity-cancelled job; nudge a rate-limited review bot) is one more entry.
    import requeue

    return {"requeue": requeue.Requeue}


MODULES = _registry

# The only values of QUEUE_WATCHER_DRY_RUN that are no dry run, in any letter case and with
# nothing around them: the workflow's `run-name` compares the same list and cannot trim.
NO_DRY_RUN = ("", "false", "0", "no", "none")


@dataclass
class Config:
    modules: list[str]
    dry_run: set[str] = field(default_factory=set)

    @classmethod
    def from_env(cls, env: dict[str, str]) -> "Config":
        known = MODULES()
        mods = list(dict.fromkeys(m.strip() for m in (env.get("QUEUE_WATCHER_MODULES") or "requeue").split(",") if m.strip()))
        if not mods:
            raise ValueError(f"QUEUE_WATCHER_MODULES names no module; known: {', '.join(sorted(known))}")
        unknown = [m for m in mods if m not in known]
        if unknown:
            raise ValueError(f"unknown module(s): {', '.join(unknown)}; known: {', '.join(sorted(known))}")
        raw = (env.get("QUEUE_WATCHER_DRY_RUN") or "").lower()
        names = {m.strip() for m in raw.split(",") if m.strip()}
        if raw in NO_DRY_RUN:
            dry = set()
        elif not names or raw.strip() in ("all", "true", "1", "yes", *NO_DRY_RUN):
            dry = set(mods)  # a padded "off" too: the run is named a dry run, so it is one
        else:
            dry = names
            bad = dry - set(known)
            if bad:
                raise ValueError(f"unknown module(s) in QUEUE_WATCHER_DRY_RUN: {', '.join(sorted(bad))}")
        return cls(modules=mods, dry_run=dry)


def run(
    api: Api,
    config: Config,
    bot: str,
    out: Callable[[str], None] = print,
    clock: Callable[[], float] = time.monotonic,
    expected: list[str] | None = None,
    plan: list[dict[str, Any]] | None = None,
    rotate: int = 0,
    would: list[dict[str, Any]] | None = None,
) -> tuple[int, list[str]]:
    """One pass over every queue repository. Returns (exit status, action log); planned
    re-queues are appended to `plan`, and those a dry-run module would plan to `would`.
    `rotate` (the run number) shifts where the pass starts, so one repository's retries
    cannot take every re-queue slot (or the time budget) run after run."""
    plan = plan if plan is not None else []
    would = would if would is not None else []
    deadline = clock() + TIME_BUDGET
    log: list[str] = []
    try:
        repos, errors = queue_repos(api, out, expected)
    except ApiError as e:
        out(f"::error::Could not list the App's repositories: {e}")
        return 1, log
    failed = errors > 0
    out(f"{len(repos)} repositories with a merge queue: {', '.join(r for r, _ in repos) or '(none)'}")
    if repos:
        start = rotate % len(repos)
        repos = repos[start:] + repos[:start]
    registry = MODULES()
    modules = [(registry[m](), m in config.dry_run) for m in config.modules]
    for full, branch in repos:
        if clock() > deadline:
            out("::warning::Out of time; the next run carries on.")
            break
        try:
            repo = Repo(full, branch, open_prs(api, full))
        except ApiError as e:
            failed = True
            out(f"::error::{full}: could not read the open pull requests: {e}")
            continue
        for module, dry in modules:
            act = Actions(api, module.name, dry, out, plan, would)
            try:
                module.run(api, repo, act, bot, out)
            except ApiError as e:
                failed = True
                out(f"::error::{full}: module {module.name}: {e}")
            log += act.log
    return (1 if failed else 0), log


def main() -> int:
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        print("::error::GH_TOKEN is empty.")
        return 1
    try:
        config = Config.from_env(dict(os.environ))
    except ValueError as e:
        print(f"::error::{e}")
        return 1
    slug = os.environ.get("APP_SLUG", "")
    if not slug:
        print("::error::APP_SLUG is empty. The watcher needs its own name to find its comments.")
        return 1
    bot = f"{slug}[bot]"
    print(f"modules: {', '.join(config.modules)}; dry-run: {', '.join(sorted(config.dry_run)) or 'none'}")
    plan: list[dict[str, Any]] = []
    would: list[dict[str, Any]] = []
    run_number = os.environ.get("GITHUB_RUN_NUMBER", "")
    status, log = run(Http(token), config, bot, expected=load_repo_list(), plan=plan,
                      rotate=int(run_number) if run_number.isdigit() else 0, would=would)
    # Written whatever the status: a marker already posted for a planned re-queue must
    # reach the `requeue` job even when another repository failed this run. Only `plan`:
    # a dry run's re-queues are reported below and never reach the write token.
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"requeue={json.dumps(plan, separators=(',', ':'))}\n")
    lines = summary(plan, would)
    print("\n".join(lines))
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("## Queue watcher\n\n")
            f.write("\n".join(f"- {line}" for line in log) or "No action.")
            f.write("\n\n" + "\n".join(lines) + "\n")
    return status


def summary(plan: list[dict[str, Any]], would: list[dict[str, Any]]) -> list[str]:
    """The run's re-queue count: those sent to the `requeue` job, and, when a dry-run
    module decided any, those a live run would have sent, one per line."""
    lines = [f"re-queues planned: {len(plan)}"]
    if would:
        lines.append(f"re-queues a live run would plan (dry run, not sent): {len(would)}")
        lines += [f"- {e['repo']}#{e['number']} at {e['head'][:12]}" for e in would]
    return lines


if __name__ == "__main__":
    # Run through the importable module, so the modules (which import `queue_watcher`)
    # and this entry point share one ApiError class.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import queue_watcher

    sys.exit(queue_watcher.main())
