#!/usr/bin/env python3
"""Is the queue watcher still running? Weekly, from `.github/workflows/queue-watcher-selfcheck.yml`.

    python3 selfcheck.py

Reads the watcher workflow's state and its newest successful live run, and compares
repos.txt with the organization's public repositories that have a merge queue rule. When
the workflow is not `active`, that run is older than MAX_AGE_MINUTES (default 60), or the
list has drifted, it opens an issue in this repository (or comments on the open one) and
exits 1, so the run is red too. When the watcher is healthy again it closes that issue.

A live run is one of `main` that acted on the queues, scheduled or dispatched: GitHub
starts the scheduled runs hours apart, so most runs may be dispatched. The run's name says
it (LIVE_TITLE, exactly). A dry run does not count, nor does a run whose name says neither,
such as one from before the workflow had a `run-name`: with only those in the last hour
the watcher is reported, never called healthy. The name is made before the run reads its
mode, so a run can be a dry run under the name live if the variable changed in between.

What it cannot see: GitHub disables every schedule of a public repository after 60 days
without activity in it, this one included, and a disabled workflow never runs to report
its own state. So this check catches a watcher that is failing, stuck or switched off by
hand while the repository is active; the inactivity case needs a check that runs from
another repository (see README.md).

Environment: GH_TOKEN (the job's GITHUB_TOKEN), GITHUB_REPOSITORY, and optionally
WATCHER_WORKFLOW (default `queue-watcher.yml`) and MAX_AGE_MINUTES.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from typing import Any, Callable

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from queue_watcher import ApiError, Http, get_pages, has_merge_queue, load_repo_list  # noqa: E402

TITLE = "Queue watcher needs attention"
MARK = "<!-- queue-watcher:selfcheck -->"
BOT = "github-actions[bot]"
# The two run names of queue-watcher.yml (its `run-name`), the only place where the list
# of runs says whether a run was a dry run.
LIVE_TITLE = "Queue watcher: live"
DRY_TITLE = "Queue watcher: dry run"
# GitHub returns at most 1,000 runs for a search by status: 10 pages of 100.
MAX_RUN_PAGES = 10


def parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def newest_live_run(api: Any, repo: str, workflow: str) -> tuple[dict[str, Any] | None, str]:
    """The newest successful live run of `main`, or None, and what was passed over before it."""
    dry = unknown = 0
    live = None
    for page in range(1, MAX_RUN_PAGES + 1):
        data = api.get(f"/repos/{repo}/actions/workflows/{workflow}/runs?branch=main&status=success&per_page=100&page={page}")
        batch = (data or {}).get("workflow_runs")
        if not isinstance(batch, list):
            raise ApiError(f"GET the runs of {workflow}: unexpected response")
        for r in batch:
            if r.get("display_title") == LIVE_TITLE:
                live = r
                break
            if r.get("display_title") == DRY_TITLE:
                dry += 1
            else:
                unknown += 1
        if live or len(batch) < 100:
            break
    if not dry and not unknown:
        return live, ""
    note = (f" Newer successful runs that do not count: {dry} dry run{'' if dry == 1 else 's'}, "
            f"{unknown} that {'does' if unknown == 1 else 'do'} not say whether they were one.")
    if unknown:
        note += " If the workflow's run name was only just added, start this check again once a live run has finished."
    return live, note


def health(api: Any, repo: str, workflow: str, max_age: int, now: datetime,
           configured: bool = True) -> tuple[bool, str]:
    if not configured:
        # Not set up yet, or switched off by removing the variable. Once the watcher has
        # ever succeeded, a missing variable is a fault, not "not set up".
        runs = api.get(f"/repos/{repo}/actions/workflows/{workflow}/runs?status=success&per_page=1") or {}
        if runs.get("workflow_runs"):
            return False, ("The variable QUEUE_WATCHER_CLIENT_ID is not set, so the watcher does not run, "
                           "but it has run before.")
        return True, "The watcher is not set up yet (no QUEUE_WATCHER_CLIENT_ID, no run ever); nothing to check."
    wf = api.get(f"/repos/{repo}/actions/workflows/{workflow}") or {}
    state = wf.get("state") or "unknown"
    if state != "active":
        return False, f"The workflow `{workflow}` is `{state}`, not `active`. Enable it from the Actions tab."
    latest, note = newest_live_run(api, repo, workflow)
    if not latest:
        return False, f"`{workflow}` has no successful live run.{note}"
    # Not `updated_at`: a re-run of one of its jobs renews that, and watches nothing.
    when = parse_time(latest["created_at"])
    age = int((now - when).total_seconds() // 60)
    if age > max_age:
        return False, (f"The newest successful live run of `{workflow}` started {age} minutes ago "
                       f"(limit {max_age}): {latest.get('html_url', '')}{note}")
    return True, f"`{workflow}` is active; its newest successful live run started {age} minutes ago."


def drift(api: Any, org: str, listed: list[str]) -> str:
    """Compare repos.txt with the organization's public repositories that have a merge
    queue rule on their default branch (public data, so the job's own token reads it).
    Returns what differs, or an empty string."""
    have = set()
    for r in get_pages(api, f"/orgs/{org}/repos?type=public", None):
        if r.get("archived") or r.get("disabled"):
            continue
        if has_merge_queue(api, r["full_name"], r.get("default_branch") or "main"):
            have.add(r["name"])
    missing, extra = sorted(have - set(listed)), sorted(set(listed) - have)
    parts = []
    if missing:
        parts.append(f"Not in repos.txt, but has a merge queue: {', '.join(missing)}.")
    if extra:
        parts.append(f"In repos.txt, but has no merge queue (or is not public): {', '.join(extra)}.")
    return " ".join(parts)


def open_issue(api: Any, repo: str) -> dict[str, Any] | None:
    """The open self-check issue: written by this workflow's token, never one whose body
    someone else wrote the marker into."""
    for issue in get_pages(api, f"/repos/{repo}/issues?state=open", None):
        user = issue.get("user") or {}
        if ("pull_request" not in issue and user.get("login") == BOT and user.get("type") == "Bot"
                and MARK in (issue.get("body") or "")):
            return issue
    return None


def run(api: Any, repo: str, workflow: str, max_age: int, now: datetime,
        out: Callable[[str], None] = print, listed: list[str] | None = None, configured: bool = True) -> int:
    try:
        ok, text = health(api, repo, workflow, max_age, now, configured)
        if listed is not None and configured:
            diff = drift(api, repo.split("/", 1)[0], listed)
            if diff:
                ok, text = False, (text + " " + diff) if not ok else diff
        out(text)
        issue = open_issue(api, repo)
        if ok:
            if issue:
                api.post(f"/repos/{repo}/issues/{issue['number']}/comments", {"body": f"Healthy again. {text}"})
                api.patch(f"/repos/{repo}/issues/{issue['number']}", {"state": "closed", "state_reason": "completed"})
            return 0
        out(f"::error::{text}")
        if issue:
            api.post(f"/repos/{repo}/issues/{issue['number']}/comments", {"body": f"Still needs attention. {text}"})
        else:
            api.post(f"/repos/{repo}/issues", {"title": TITLE, "body": f"{MARK}\n{text}"})
        return 1
    except ApiError as e:
        out(f"::error::Self-check could not read or write: {e}")
        return 1


class _Http(Http):
    def patch(self, path: str, body: dict[str, Any]) -> Any:
        return self._request("PATCH", path, body)


def main() -> int:
    return run(
        _Http(os.environ.get("GH_TOKEN", "")),
        os.environ["GITHUB_REPOSITORY"],
        os.environ.get("WATCHER_WORKFLOW") or "queue-watcher.yml",
        int(os.environ.get("MAX_AGE_MINUTES") or 60),
        datetime.now(timezone.utc),
        listed=load_repo_list(),
        configured=bool(os.environ.get("CLIENT_ID_SET")),
    )


if __name__ == "__main__":
    sys.exit(main())
