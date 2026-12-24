"""Unit tests for the queue watcher, against a fake GitHub API fed from fixtures/."""

from __future__ import annotations

import base64
import contextlib
import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import urllib.parse
from unittest import mock
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import enqueue as eq  # noqa: E402
import queue_watcher as qw  # noqa: E402
import requeue as rq  # noqa: E402
import selfcheck as sc  # noqa: E402

REPO = "octo/app"
BOT = "queue-watcher[bot]"
HEAD = "1" * 40
GROUP = "2" * 40
NOW = "2026-12-08T15:50:00Z"  # a run's time: minutes after the fixture's removal


def fixture(name: str) -> Any:
    return json.loads((HERE / "fixtures" / f"{name}.json").read_text())


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


class Fake:
    """A GitHub API in memory. GET answers come from `routes` (longest matching path
    prefix wins); a missing route is a 404. Every write is recorded."""

    def __init__(self) -> None:
        self.prs = [fixture("pr_node")]
        self.detail = fixture("detail_node")
        self.routes: dict[str, Any] = {
            "/installation/repositories": {"repositories": [
                {"full_name": REPO, "default_branch": "main"},
                {"full_name": "octo/plain", "default_branch": "main"},
                {"full_name": "octo/old", "default_branch": "main", "archived": True},
            ]},
            f"/repos/{REPO}/rules/branches/main": [{"type": "pull_request"}, {"type": "merge_queue", "parameters": {}}],
            "/repos/octo/plain/rules/branches/main": [{"type": "pull_request"}],
            f"/repos/{REPO}/contents/.github/CODEOWNERS": {"content": b64("# owners\n* @owner @octo/team\n")},
            f"/repos/{REPO}/issues/7/comments": [],
            f"/repos/{REPO}/actions/runs?event=merge_group": fixture("merge_group_runs"),
            f"/repos/{REPO}/actions/runs/900/jobs": fixture("jobs_capacity"),
            # The entry's earlier, rebuilt group: its jobs were cancelled mid-run.
            f"/repos/{REPO}/actions/runs/800/jobs": fixture("jobs_real_failure"),
            f"/repos/{REPO}/commits/{GROUP}/check-runs": fixture("check_runs"),
        }
        self.gets: list[str] = []
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.deletes: list[str] = []
        # The re-queues the watch job planned, as (id, head): what the `requeue` job sends.
        self.mutations: list[dict[str, Any]] = []
        self.plan: list[dict[str, Any]] = []

    # The Api protocol
    def get(self, path: str) -> Any:
        self.gets.append(path)
        for key in sorted(self.routes, key=len, reverse=True):
            if path == key or path.startswith(key + "?") or ("?" in key and path.startswith(key + "&")):
                return copy.deepcopy(self.routes[key])
        raise qw.ApiError(f"GET {path.split('?')[0]}: HTTP 404")

    def post(self, path: str, body: dict[str, Any]) -> Any:
        self.posts.append((path, body))
        return {"id": 1000 + len(self.posts)}

    def delete(self, path: str) -> Any:
        self.deletes.append(path)
        return None

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query is qw.OPEN_PRS_QUERY:
            return {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                                                    "nodes": copy.deepcopy(self.prs)}}}
        if query is rq.DETAIL_QUERY:
            return {"node": copy.deepcopy(self.detail)}
        if query is qw.ENQUEUE_MUTATION:
            raise AssertionError("the watch job's token never sends the re-queue mutation")
        raise AssertionError("unexpected query")

    # Helpers for the tests
    def set_reason(self, reason: str) -> None:
        self.prs[0]["timelineItems"]["nodes"][-1]["reason"] = reason

    def comments(self) -> list[str]:
        return [b["body"] for p, b in self.posts if p.endswith("/comments")]

    def labels(self) -> list[str]:
        return [lab for p, b in self.posts if p.endswith("/labels") and "labels" in b for lab in b["labels"]]

    def my_comment(self, body: str, login: str = BOT, at: str = "2026-12-08T15:20:00Z") -> None:
        """A comment on #7. The default time is before the fixture's add to the queue, so
        a `requeued` marker there is a re-queue that landed."""
        self.routes[f"/repos/{REPO}/issues/7/comments"].append({"user": {"login": login}, "body": body, "created_at": at})


def run(fake: Fake, dry: bool = False, now: str = NOW) -> tuple[int, list[str], list[str]]:
    out: list[str] = []
    cfg = qw.Config(modules=["requeue"], dry_run={"requeue"} if dry else set())
    with mock.patch.object(rq, "utc_now", lambda: sc.parse_time(now)):
        status, log = qw.run(fake, cfg, BOT, out=out.append, plan=fake.plan)
    fake.mutations = [{"id": e["id"], "head": e["head"]} for e in fake.plan]
    return status, log, out


class RequeueCases(unittest.TestCase):
    def test_timeout_is_requeued_once_with_a_marker(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        status, _, _ = run(f)
        self.assertEqual(status, 0)
        self.assertEqual(f.mutations, [{"id": "PR_kwDOA", "head": HEAD}])
        self.assertEqual(f.plan, [{"repo": "app", "number": 7, "id": "PR_kwDOA", "head": HEAD}])
        self.assertEqual(len(f.comments()), 1)
        self.assertIn(rq.marker("requeued", HEAD), f.comments()[0])
        self.assertIn("approved by @owner", f.comments()[0])
        self.assertEqual(f.labels(), [])
        # A timeout needs no look at the checks.
        self.assertFalse(any("/actions/runs" in g for g in f.gets))

    def test_capacity_is_requeued(self) -> None:
        f = Fake()  # failed_checks; the only job failed before the removal had no runner
        status, _, _ = run(f)
        self.assertEqual(status, 0)
        self.assertEqual(len(f.mutations), 1)
        self.assertIn("capacity", f.comments()[0])
        # Only the entry's newest group, and only this pull request's runs, were read.
        self.assertTrue(any("/actions/runs/900/jobs" in g for g in f.gets))
        self.assertFalse(any("/actions/runs/800/jobs" in g or "/actions/runs/700/jobs" in g for g in f.gets))

    def test_runner_assigned_but_no_step_started_is_capacity(self) -> None:
        f = Fake()
        jobs = fixture("jobs_capacity")
        jobs["jobs"][1]["runner_id"] = 42
        jobs["jobs"][1]["steps"] = [{"name": "Set up job", "status": "completed", "conclusion": "cancelled", "started_at": None}]
        f.routes[f"/repos/{REPO}/actions/runs/900/jobs"] = jobs
        run(f)
        self.assertEqual(len(f.mutations), 1)

    def test_a_failure_hidden_by_a_later_attempt_still_counts(self) -> None:
        f = Fake()
        jobs = fixture("jobs_capacity")
        retry = copy.deepcopy(fixture("jobs_real_failure")["jobs"][1])  # attempt 1 failed before the removal
        jobs["jobs"].append(retry)
        f.routes[f"/repos/{REPO}/actions/runs/900/jobs"] = jobs
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertTrue(any("/actions/runs/900/jobs?filter=all" in g for g in f.gets))
        self.assertTrue(any("/check-runs?filter=all" in g for g in f.gets))

    def test_real_failure_gets_label_and_one_comment_with_links(self) -> None:
        f = Fake()
        f.routes[f"/repos/{REPO}/actions/runs/900/jobs"] = fixture("jobs_real_failure")
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertEqual(f.labels(), ["queue-failed"])
        (body,) = f.comments()
        self.assertIn(rq.marker("failed", HEAD), body)
        self.assertIn("[app (iPhone)](https://github.com/octo/app/actions/runs/900/job/202)", body)
        self.assertNotIn("app (iPad)", body)  # a capacity cancel beside a real failure is not listed
        self.assertIn((f"/repos/{REPO}/labels", {"name": "queue-failed", "color": "d73a4a",
                                                 "description": rq.LABEL_FAILED[2]}), f.posts)

    def test_failure_of_a_check_from_another_app_is_real(self) -> None:
        f = Fake()
        runs = fixture("check_runs")
        runs["check_runs"][1]["conclusion"] = "failure"
        f.routes[f"/repos/{REPO}/commits/{GROUP}/check-runs"] = runs
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertIn("[external scan](https://ci.example/555)", f.comments()[0])

    def test_a_run_that_failed_to_start_is_real(self) -> None:
        f = Fake()
        f.routes[f"/repos/{REPO}/actions/runs/900/jobs"] = {"jobs": []}
        status, _, _ = run(f)
        self.assertEqual((status, f.mutations), (0, []))
        self.assertIn("[CI](https://github.com/octo/app/actions/runs/900)", f.comments()[0])

    def test_no_run_found_is_a_notice_not_a_requeue(self) -> None:
        f = Fake()
        f.routes[f"/repos/{REPO}/actions/runs?event=merge_group"] = {"workflow_runs": []}
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertIn("No merge-queue workflow run was found", f.comments()[0])

    def test_approval_before_the_head_push_needs_reapproval(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        # Approved 14:00; the head was force-pushed 15:00:03. The review's commit field is
        # not read at all: GitHub reported exactly this old approval against the new head.
        f.detail["reviews"]["nodes"][1]["submittedAt"] = "2026-12-08T14:00:00Z"
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertEqual(f.labels(), ["needs-reapproval"])
        (body,) = f.comments()
        self.assertIn(rq.marker("reapproval", HEAD), body)

    def test_approval_between_commit_date_and_push_does_not_count(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.detail["timelineItems"]["nodes"] = []  # a plain push: the check suite dates it
        f.detail["reviews"]["nodes"][1]["submittedAt"] = "2026-12-08T15:00:04Z"  # after commit, before suite
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertEqual(f.labels(), ["needs-reapproval"])

    def test_unknown_push_time_needs_reapproval(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.detail["timelineItems"]["nodes"] = []
        f.detail["commits"]["nodes"][0]["commit"]["checkSuites"]["nodes"] = []
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertIn("could not be established", f.comments()[0])

    def test_reapproval_after_the_notice_requeues_and_clears_the_label(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.my_comment(rq.marker("reapproval", HEAD) + "\nheld")
        f.prs[0]["labels"] = {"nodes": [{"name": "needs-reapproval"}]}
        run(f)
        self.assertEqual(len(f.mutations), 1)
        self.assertEqual(f.deletes, [f"/repos/{REPO}/issues/7/labels/needs-reapproval"])

    def test_a_label_left_from_an_earlier_head_is_cleared_too(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.my_comment(rq.marker("reapproval", "9" * 40))
        f.prs[0]["labels"] = {"nodes": [{"name": "needs-reapproval"}, {"name": "other"}]}
        run(f)
        self.assertEqual(f.deletes, [f"/repos/{REPO}/issues/7/labels/needs-reapproval"])

    def test_no_label_no_removal(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        run(f)
        self.assertEqual(f.deletes, [])

    def test_the_marker_is_written_before_the_enqueue_is_planned(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        seen: list[int] = []
        real = qw.Actions.enqueue

        def spy(act: qw.Actions, repo: str, pr: qw.PullRequest) -> None:
            seen.append(len(f.comments()))
            real(act, repo, pr)

        qw.Actions.enqueue = spy  # type: ignore[method-assign]
        try:
            run(f)
        finally:
            qw.Actions.enqueue = real  # type: ignore[method-assign]
        self.assertEqual(seen, [1])
        self.assertEqual(len(f.plan), 1)

    def test_a_planned_requeue_that_never_landed_is_planned_again_without_a_new_comment(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        # The marker is newer than the last add: the `requeue` job never got it queued.
        f.my_comment(rq.marker("requeued", HEAD), at="2026-12-08T15:45:00Z")
        status, _, out = run(f)
        self.assertEqual(status, 0)
        self.assertEqual(f.mutations, [{"id": "PR_kwDOA", "head": HEAD}])
        self.assertEqual((f.comments(), f.labels()), ([], []))
        self.assertTrue(any("never landed" in line for line in out))

    def test_a_planned_requeue_that_never_landed_still_needs_the_approval(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.my_comment(rq.marker("requeued", HEAD), at="2026-12-08T15:45:00Z")
        f.detail["reviews"]["nodes"] = []
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertEqual(f.labels(), ["needs-reapproval"])

    def never_landed(self) -> Fake:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.my_comment(rq.marker("requeued", HEAD), at="2026-12-08T15:45:00Z")
        return f

    def test_a_requeue_github_keeps_refusing_stops_with_one_notice(self) -> None:
        """A run every 5 minutes for two hours, each one refused."""
        f = self.never_landed()
        plans = []
        for minute in range(50, 170, 5):
            now = f"2026-12-08T{15 + minute // 60}:{minute % 60:02}:00Z"
            before = len(f.comments())
            f.plan.clear()
            status, _, _ = run(f, now=now)
            self.assertEqual(status, 0)
            plans.append(len(f.mutations))
            for body in f.comments()[before:]:
                f.my_comment(body, at=now)
        self.assertEqual(plans, [1] * 5 + [0] * 19)  # 15:50 to 16:10, after the first at 15:45
        self.assertEqual(f.labels(), ["queue-failed"])
        [body] = f.comments()
        self.assertTrue(body.startswith(rq.marker("failed", HEAD) + "\n"))
        self.assertIn("planned to put it back, but it was not back in the queue after 30 minutes", body)
        self.assertNotIn("tried", body)
        # A failed call to GitHub ends here too, so no cause is stated as a fact.
        self.assertIn("GitHub did not accept or confirm the add in that time", body)
        self.assertIn("The watcher does not know why", body)
        self.assertIn("Possible reasons: a conflict with the base branch,", body)
        self.assertNotIn("refuse", body)
        for word in ("token", "key", "permission"):
            self.assertNotIn(word, body.lower())

    def test_the_stop_needs_no_approval_and_no_free_slot(self) -> None:
        f = self.never_landed()
        f.detail["reviews"]["nodes"] = []
        with mock.patch.object(qw, "MAX_REQUEUES", 0):
            run(f, now="2026-12-08T16:20:00Z")
        self.assertEqual((f.mutations, f.labels(), len(f.comments())), ([], ["queue-failed"], 1))

    def test_the_stop_takes_the_reapproval_label_away(self) -> None:
        f = self.never_landed()
        f.detail["reviews"]["nodes"] = []
        f.my_comment(rq.marker("reapproval", HEAD), at="2026-12-08T15:50:00Z")
        f.prs[0]["labels"] = {"nodes": [{"name": "needs-reapproval"}, {"name": "other"}]}
        run(f, now="2026-12-08T16:20:00Z")
        self.assertEqual(f.deletes, [f"/repos/{REPO}/issues/7/labels/needs-reapproval"])
        [body] = f.comments()
        self.assertIn("A new approval does not start the tries again", body)

    def test_the_stop_removes_no_label_that_is_not_there(self) -> None:
        f = self.never_landed()
        run(f, now="2026-12-08T16:20:00Z")
        self.assertEqual((f.labels(), f.deletes), (["queue-failed"], []))

    def test_the_stop_is_finished_by_the_next_run_when_the_label_cannot_be_removed(self) -> None:
        """The comment carries the marker that ends it, so it goes last."""
        f = self.never_landed()
        f.prs[0]["labels"] = {"nodes": [{"name": "needs-reapproval"}]}
        with mock.patch.object(f, "delete", side_effect=qw.ApiError("DELETE: HTTP 502")):
            status, _, _ = run(f, now="2026-12-08T16:20:00Z")
        self.assertEqual((status, f.comments()), (1, []))
        run(f, now="2026-12-08T16:25:00Z")
        self.assertEqual((len(f.deletes), len(f.comments())), (1, 1))

    def test_a_marker_without_a_readable_time_stops(self) -> None:
        for at in ("", "yesterday", "2026-12-08T15:45:00"):
            f = self.never_landed()
            f.routes[f"/repos/{REPO}/issues/7/comments"][0]["created_at"] = at
            f.prs[0]["timelineItems"]["nodes"] = f.prs[0]["timelineItems"]["nodes"][-1:]
            run(f)
            self.assertEqual((f.mutations, f.labels()), ([], ["queue-failed"]), at)

    def test_a_new_push_starts_over_after_the_stop(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.my_comment(rq.marker("requeued", "9" * 40), at="2026-12-08T10:00:00Z")
        f.my_comment(rq.marker("failed", "9" * 40), at="2026-12-08T10:30:00Z")
        run(f)
        self.assertEqual(len(f.mutations), 1)
        self.assertIn(rq.marker("requeued", HEAD), f.comments()[0])

    def test_added_by_hand_after_the_stop_is_left_alone(self) -> None:
        f = self.never_landed()
        f.prs[0]["timelineItems"]["nodes"].append(
            {"__typename": "AddedToMergeQueueEvent", "createdAt": "2026-12-08T16:30:00Z"})
        run(f, now="2026-12-08T16:40:00Z")
        self.assertEqual((f.mutations, f.posts), ([], []))

    def test_an_overlapping_runs_stop_notice_is_not_repeated(self) -> None:
        """Another run posts the notice after this one read the comments."""
        f = self.never_landed()
        get, reads = f.get, []

        def racing(path: str) -> Any:
            answer = get(path)
            if "/issues/7/comments" in path:
                reads.append(path)
                if len(reads) == 1:
                    f.my_comment(rq.marker("failed", HEAD), at="2026-12-08T16:19:59Z")
            return answer

        f.get = racing  # type: ignore[method-assign]
        run(f, now="2026-12-08T16:20:00Z")
        self.assertEqual(len(reads), 2)
        self.assertEqual((f.mutations, f.posts), ([], []))

    def test_a_dry_run_only_logs_the_stop(self) -> None:
        f = self.never_landed()
        _, log, _ = run(f, dry=True, now="2026-12-08T16:20:00Z")
        self.assertEqual((f.mutations, f.posts), ([], []))
        self.assertEqual(len([x for x in log if "[dry-run] would comment" in x]), 1)

    def test_the_retries_end_well_before_the_self_check_calls_the_watcher_stale(self) -> None:
        self.assertLessEqual(rq.RETRY_MINUTES, 30)

    def test_a_marker_in_the_same_second_as_the_add_counts_as_landed(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.my_comment(rq.marker("requeued", HEAD), at=f.prs[0]["timelineItems"]["nodes"][0]["createdAt"])
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertEqual(f.labels(), ["queue-failed"])

    def test_a_module_listed_twice_plans_one_requeue(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        cfg = qw.Config.from_env({"QUEUE_WATCHER_MODULES": "requeue, requeue"})
        self.assertEqual(cfg.modules, ["requeue"])
        qw.run(f, qw.Config(modules=["requeue", "requeue"]), BOT, out=lambda _: None, plan=f.plan)
        self.assertEqual(len(f.plan), 1)

    def test_the_starting_repository_rotates_with_the_run_number(self) -> None:
        f = Fake()
        f.routes["/repos/octo/plain/rules/branches/main"] = [{"type": "merge_queue"}]
        seen: list[str] = []
        real = f.graphql

        def spy(query: str, variables: dict[str, Any]) -> dict[str, Any]:
            if query is qw.OPEN_PRS_QUERY:
                seen.append(variables["name"])
            return real(query, variables)

        f.graphql = spy  # type: ignore[method-assign]
        for rotate in (0, 1, 2):
            qw.run(f, qw.Config(modules=["requeue"]), BOT, out=lambda _: None, rotate=rotate)
        self.assertEqual(seen, ["app", "plain", "plain", "app", "app", "plain"])

    def test_the_plan_is_capped_per_run(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.plan.extend([{"repo": "x", "number": n, "id": f"PR_{n}", "head": HEAD} for n in range(qw.MAX_REQUEUES)])
        _, _, out = run(f)
        self.assertEqual((len(f.plan), f.comments()), (qw.MAX_REQUEUES, []))
        self.assertTrue(any("next run carries on" in line for line in out))

    def test_more_than_100_reviews_are_all_read(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        bot_reviews = [{"state": "COMMENTED", "submittedAt": "2026-12-08T15:30:00Z", "author": {"login": "coderabbitai", "__typename": "Bot"}}] * 100
        f.detail["reviews"] = {"pageInfo": {"hasPreviousPage": True, "startCursor": "c1"}, "nodes": bot_reviews}
        older = fixture("detail_node")["reviews"]["nodes"]
        gql = f.graphql
        seen: list[Any] = []

        def paged(q: str, v: dict[str, Any]) -> dict[str, Any]:
            if q is rq.REVIEWS_QUERY:
                seen.append(v["before"])
                return {"node": {"reviews": {"pageInfo": {"hasPreviousPage": False, "startCursor": None}, "nodes": older}}}
            return gql(q, v)

        f.graphql = paged  # type: ignore[method-assign]
        run(f)
        self.assertEqual((seen, len(f.mutations)), (["c1"], 1))

    def test_reapproval_notice_is_posted_once(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.detail["reviews"]["nodes"][1]["submittedAt"] = "2026-12-08T14:00:00Z"
        f.my_comment(rq.marker("reapproval", HEAD))
        run(f)
        self.assertEqual(f.posts, [])

    def test_non_owner_author_and_bot_approvals_do_not_count(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.detail["reviews"]["nodes"] = [
            {"state": "APPROVED", "submittedAt": "2026-12-08T15:30:00Z", "author": {"login": "someone", "__typename": "User"}},
            {"state": "APPROVED", "submittedAt": "2026-12-08T15:30:00Z", "author": {"login": "contributor", "__typename": "User"}},
            {"state": "APPROVED", "submittedAt": "2026-12-08T15:30:00Z", "author": {"login": "helper", "__typename": "Bot"}},
        ]
        run(f)
        self.assertEqual(f.mutations, [])

    def test_only_an_approval_by_a_user_counts(self) -> None:
        """GraphQL names an app bot by its bare slug, so only the type tells it from a
        person. Each of these has a code owner's login and write access."""
        owner = {"login": "owner"}
        for author in ({**owner, "__typename": "Bot"}, {**owner, "__typename": "Mannequin"},
                       {**owner, "__typename": "Organization"}, {**owner, "__typename": "EnterpriseUserAccount"},
                       {**owner, "__typename": "SomethingNew"}, {**owner, "__typename": None}, owner,
                       {"__typename": "User"}, None):
            for codeowners in (True, False):
                f = Fake()
                f.set_reason("checks_timed_out")
                if not codeowners:
                    del f.routes[f"/repos/{REPO}/contents/.github/CODEOWNERS"]
                    f.routes[f"/repos/{REPO}/collaborators/owner/permission"] = {"permission": "admin"}
                f.detail["reviews"]["nodes"] = [
                    {"state": "APPROVED", "submittedAt": "2026-12-08T15:30:00Z", "author": author}]
                run(f)
                self.assertEqual((f.mutations, f.labels()), ([], ["needs-reapproval"]), (author, codeowners))

    def test_a_bots_review_leaves_a_users_approval_standing(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.detail["reviews"]["nodes"].append({"state": "CHANGES_REQUESTED", "submittedAt": "2026-12-08T15:30:00Z",
                                             "author": {"login": "owner", "__typename": "Bot"}})
        run(f)
        self.assertEqual(len(f.mutations), 1)

    def test_every_review_query_asks_for_the_authors_type(self) -> None:
        for query in (rq.REVIEWS_QUERY, rq.DETAIL_QUERY):
            self.assertIn("nodes { state submittedAt author { login __typename } }", query)

    def test_owner_approval_later_dismissed_does_not_count(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.detail["reviews"]["nodes"].append(
            {"state": "DISMISSED", "submittedAt": "2026-12-08T15:21:00Z", "author": {"login": "owner", "__typename": "User"}})
        run(f)
        self.assertEqual(f.mutations, [])

    def test_owner_approval_then_changes_requested_does_not_count(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.detail["reviews"]["nodes"].append(
            {"state": "CHANGES_REQUESTED", "submittedAt": "2026-12-08T15:21:00Z", "author": {"login": "owner", "__typename": "User"}})
        run(f)
        self.assertEqual(f.mutations, [])

    def test_without_codeowners_write_access_counts(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        del f.routes[f"/repos/{REPO}/contents/.github/CODEOWNERS"]
        f.routes[f"/repos/{REPO}/collaborators/owner/permission"] = {"permission": "write", "role_name": "write"}
        run(f)
        self.assertEqual(len(f.mutations), 1)
        f2 = Fake()
        f2.set_reason("checks_timed_out")
        del f2.routes[f"/repos/{REPO}/contents/.github/CODEOWNERS"]
        f2.routes[f"/repos/{REPO}/collaborators/owner/permission"] = {"permission": "read", "role_name": "triage"}
        run(f2)
        self.assertEqual(f2.mutations, [])

    def test_second_timeout_at_the_same_sha_is_not_requeued(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.my_comment(rq.marker("requeued", HEAD) + "\nRe-queued once")
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertEqual(f.labels(), ["queue-failed"])
        (body,) = f.comments()
        self.assertIn(rq.marker("failed", HEAD), body)
        self.assertIn("already re-queued it once", body)

    def test_second_capacity_removal_at_the_same_sha_is_not_requeued(self) -> None:
        f = Fake()
        f.my_comment(rq.marker("requeued", HEAD))
        run(f)
        self.assertEqual(f.mutations, [])
        self.assertIn("capacity", f.comments()[0])

    def test_a_new_head_gets_its_own_requeue(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.my_comment(rq.marker("requeued", "9" * 40))
        run(f)
        self.assertEqual(len(f.mutations), 1)

    def test_already_in_queue_is_a_no_op(self) -> None:
        f = Fake()
        f.prs[0]["isInMergeQueue"] = True
        status, log, out = run(f)
        self.assertEqual((status, log, f.posts, f.mutations), (0, [], [], []))
        self.assertTrue(any("in the queue already" in line for line in out))

    def test_re_added_after_the_removal_is_a_no_op(self) -> None:
        f = Fake()
        f.prs[0]["timelineItems"]["nodes"].append({"__typename": "AddedToMergeQueueEvent", "createdAt": "2026-12-08T16:00:00Z"})
        run(f)
        self.assertEqual((f.posts, f.mutations), ([], []))

    def test_other_reasons_and_drafts_are_ignored(self) -> None:
        for reason in ("manual", "merged", "merge_conflict"):
            f = Fake()
            f.set_reason(reason)
            run(f)
            self.assertEqual((f.posts, f.mutations), ([], []), reason)
        f = Fake()
        f.prs[0]["isDraft"] = True
        run(f)
        self.assertEqual((f.posts, f.mutations), ([], []))

    def test_failure_comment_is_deduplicated_per_sha(self) -> None:
        f = Fake()
        f.routes[f"/repos/{REPO}/actions/runs/900/jobs"] = fixture("jobs_real_failure")
        f.my_comment(rq.marker("failed", HEAD))
        run(f)
        self.assertEqual((f.posts, f.mutations), ([], []))
        self.assertFalse(any("/actions/" in g for g in f.gets))  # nothing more is read

    def test_a_marker_from_someone_else_does_not_count(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.my_comment(rq.marker("requeued", HEAD), login="mallory")
        run(f)
        self.assertEqual(len(f.mutations), 1)

    def test_pushed_after_the_removal_is_left_alone(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.detail["timelineItems"]["nodes"][1]["createdAt"] = "2026-12-08T16:00:00Z"
        run(f)
        self.assertEqual((f.posts, f.mutations), ([], []))

    def test_head_moved_while_read_is_left_alone(self) -> None:
        f = Fake()
        f.detail["headRefOid"] = "8" * 40
        run(f)
        self.assertEqual((f.posts, f.mutations), ([], []))

    def test_dry_run_logs_every_action_and_writes_nothing(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        status, log, _ = run(f, dry=True)
        # Nothing planned, so the `requeue` job does not run and no write token is minted.
        self.assertEqual((status, f.posts, f.plan, f.deletes), (0, [], [], []))
        self.assertTrue(any("[dry-run] would re-enqueue octo/app#7" in line for line in log))
        self.assertTrue(any("[dry-run] would comment" in line for line in log))

    def test_dry_run_counts_what_a_live_run_would_plan(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        would: list[dict[str, Any]] = []
        qw.run(f, qw.Config(modules=["requeue"], dry_run={"requeue"}), BOT, out=lambda _: None,
               plan=f.plan, would=would)
        live = Fake()
        live.set_reason("checks_timed_out")
        run(live)
        # The same entry a live run sends to the `requeue` job, kept apart from `plan`.
        self.assertEqual((f.plan, would), ([], live.plan))

    def test_dry_run_keeps_the_per_run_cap(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        would = [{"repo": "x", "number": n, "id": f"PR_{n}", "head": HEAD} for n in range(qw.MAX_REQUEUES)]
        out: list[str] = []
        qw.run(f, qw.Config(modules=["requeue"], dry_run={"requeue"}), BOT, out=out.append,
               plan=f.plan, would=would)
        self.assertEqual((len(would), f.plan), (qw.MAX_REQUEUES, []))
        self.assertTrue(any("next run carries on" in line for line in out))

    def main_output(self, f: Fake, dry: str) -> tuple[int, str, str, str]:
        with tempfile.TemporaryDirectory() as d:
            out_file, summary_file = Path(d) / "output", Path(d) / "summary"
            env = {"GH_TOKEN": "t", "APP_SLUG": "queue-watcher", "GITHUB_OUTPUT": str(out_file),
                   "GITHUB_STEP_SUMMARY": str(summary_file), "QUEUE_WATCHER_MODULES": "requeue",
                   "QUEUE_WATCHER_DRY_RUN": dry}
            stdout = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(qw, "Http", lambda token: f), \
                    contextlib.redirect_stdout(stdout):
                status = qw.main()
            return status, out_file.read_text(), summary_file.read_text(), stdout.getvalue()

    def test_without_its_own_name_the_run_stops_before_it_reads_anything(self) -> None:
        for env in ({"GH_TOKEN": "t"}, {"GH_TOKEN": "t", "APP_SLUG": ""}):
            f = Fake()
            f.set_reason("checks_timed_out")
            stdout = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(qw, "Http", lambda token: f), \
                    contextlib.redirect_stdout(stdout):
                status = qw.main()
            self.assertEqual((status, f.gets, f.posts), (1, [], []))
            self.assertIn("::error::APP_SLUG is empty", stdout.getvalue())

    def test_a_module_list_that_names_none_stops_the_run(self) -> None:
        for modules in (",", " ", " , ,"):
            f, stdout = Fake(), io.StringIO()
            env = {"GH_TOKEN": "t", "APP_SLUG": "queue-watcher", "QUEUE_WATCHER_MODULES": modules}
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(qw, "Http", lambda token: f), \
                    contextlib.redirect_stdout(stdout):
                status = qw.main()
            self.assertEqual((status, f.gets), (1, []), modules)
            self.assertIn("::error::QUEUE_WATCHER_MODULES names no module", stdout.getvalue())

    def test_dry_run_summary_lists_the_requeues_and_the_output_stays_empty(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        status, output, summary, stdout = self.main_output(f, "all")
        self.assertEqual((status, output, f.posts), (0, "requeue=[]\n", []))
        for text in (stdout, summary):
            self.assertIn("re-queues planned: 0", text)
            self.assertIn("re-queues a live run would plan (dry run, not sent): 1", text)
            self.assertIn(f"- app#7 at {HEAD[:12]}", text)

    def test_live_output_carries_exactly_the_logged_requeues(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        status, output, summary, stdout = self.main_output(f, "")
        entries = json.loads(output[len("requeue="):])
        self.assertEqual((status, entries), (0, [{"repo": "app", "number": 7, "id": "PR_kwDOA", "head": HEAD}]))
        logged = [line for line in stdout.splitlines() if " re-enqueue " in line]
        self.assertEqual(logged, [f"[requeue] re-enqueue octo/app#7 at {HEAD[:12]}"])
        self.assertIn("re-queues planned: 1", stdout)
        self.assertNotIn("would plan", stdout + summary)

    def test_the_plan_reaches_the_step_output_even_when_the_run_fails(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.routes["/installation/repositories"]["repositories"].append({"full_name": "octo/gone", "default_branch": "main"})
        with tempfile.TemporaryDirectory() as d:
            out_file = Path(d) / "output"
            env = {"GH_TOKEN": "t", "APP_SLUG": "queue-watcher", "GITHUB_OUTPUT": str(out_file),
                   "QUEUE_WATCHER_MODULES": "requeue"}
            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(qw, "Http", lambda token: f), \
                    contextlib.redirect_stdout(io.StringIO()):
                status = qw.main()
            line = out_file.read_text()
        self.assertEqual(status, 1)
        self.assertTrue(line.startswith("requeue=") and line.endswith("\n"))
        self.assertEqual(json.loads(line[len("requeue="):]), [{"repo": "app", "number": 7, "id": "PR_kwDOA", "head": HEAD}])


class Enqueue(unittest.TestCase):
    """enqueue.py, the only code that runs with the write token: one mutation, checked inputs."""

    ENV = {"GH_TOKEN": "t", "OWNER": "octo", "REPO": "app", "NUMBER": "7", "PR_ID": "PR_kwDOA", "HEAD": HEAD}

    class Api:
        def __init__(self, error: str | None = None) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []
            self.error = error

        def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
            self.calls.append((query, variables))
            if self.error:
                raise qw.ApiError(self.error)
            return {"enqueuePullRequest": {"mergeQueueEntry": {"id": "MQE_1"}}}

        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"enqueue.py must not call {name}")

    def go(self, env: dict[str, str], api: "Enqueue.Api") -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            return eq.main(env, api_for=lambda token: api, listed=["app"])

    def test_sends_exactly_the_one_mutation_with_the_checked_head(self) -> None:
        api = self.Api()
        self.assertEqual(self.go(dict(self.ENV), api), 0)
        self.assertEqual(api.calls, [(qw.ENQUEUE_MUTATION, {"id": "PR_kwDOA", "head": HEAD})])
        self.assertIn("expectedHeadOid: $head", qw.ENQUEUE_MUTATION)
        # One mutation field in the document, and it is enqueuePullRequest.
        self.assertEqual(qw.ENQUEUE_MUTATION.count("(input:"), 1)
        self.assertIn("enqueuePullRequest(input:", qw.ENQUEUE_MUTATION)

    def test_a_refusal_fails_the_leg(self) -> None:
        api = self.Api("POST /graphql: FORBIDDEN: Resource not accessible by integration")
        self.assertEqual(self.go(dict(self.ENV), api), 1)

    def test_hostile_or_unlisted_inputs_send_nothing(self) -> None:
        for key, value in [("REPO", "other"), ("REPO", "../app"), ("OWNER", "a b"), ("NUMBER", "0"),
                           ("NUMBER", "7;x"), ("NUMBER", "12345678901"), ("PR_ID", "PR_x y"), ("PR_ID", "PR_$(id)"), ("HEAD", "1" * 39), ("HEAD", "G" * 40),
                           ("GH_TOKEN", "")]:
            api = self.Api()
            env = dict(self.ENV, **{key: value})
            self.assertEqual(self.go(env, api), 1, (key, value))
            self.assertEqual(api.calls, [], (key, value))

    def test_legacy_node_ids_and_large_numbers_are_accepted(self) -> None:
        api = self.Api()
        env = dict(self.ENV, PR_ID="MDExOlB1bGxSZXF1ZXN0MQ==", NUMBER="12345678")
        self.assertEqual(self.go(env, api), 0)
        self.assertEqual(api.calls, [(qw.ENQUEUE_MUTATION, {"id": "MDExOlB1bGxSZXF1ZXN0MQ==", "head": HEAD})])

    def test_the_real_repos_txt_is_the_allow_list(self) -> None:
        self.assertEqual(eq.check(dict(self.ENV, REPO="district-assurance"), qw.load_repo_list())[0],
                         "octo/district-assurance")


class Discovery(unittest.TestCase):
    def test_only_repositories_with_a_merge_queue_rule(self) -> None:
        f = Fake()
        f.routes["/installation/repositories"]["repositories"].append({"full_name": "octo/gone", "default_branch": "main"})
        out: list[str] = []
        self.assertEqual(qw.queue_repos(f, out.append), ([(REPO, "main")], 1))
        self.assertTrue(any("octo/gone" in line for line in out))  # 404 on rules: skipped, said
        self.assertFalse(any("octo/old" in g for g in f.gets))  # archived: never read

    def test_a_listed_repository_without_a_queue_is_warned_about(self) -> None:
        out: list[str] = []
        qw.queue_repos(Fake(), out.append, expected=["app", "plain"])
        self.assertEqual([line for line in out if "plain" in line][0][:9], "::warning")
        self.assertFalse(any(" app " in line for line in out))

    def test_repos_txt_is_a_sorted_list_of_names(self) -> None:
        names = qw.load_repo_list()
        self.assertEqual(names, sorted(set(names)))
        for name in names:
            self.assertRegex(name, r"^[A-Za-z0-9._-]+$")
        self.assertIn(".github", names)

    def test_unreadable_rules_fail_the_run_but_the_rest_is_watched(self) -> None:
        f = Fake()
        f.set_reason("checks_timed_out")
        f.routes["/installation/repositories"]["repositories"].append({"full_name": "octo/gone", "default_branch": "main"})
        status, _, _ = run(f)
        self.assertEqual((status, len(f.mutations)), (1, 1))

    def test_listing_failure_fails_the_run(self) -> None:
        f = Fake()
        del f.routes["/installation/repositories"]
        status, _, _ = run(f)
        self.assertEqual(status, 1)

    def test_one_repository_failing_does_not_stop_the_rest(self) -> None:
        f = Fake()
        f.routes["/repos/octo/plain/rules/branches/main"] = [{"type": "merge_queue"}]
        calls = {"n": 0}
        real = f.graphql

        def flaky(query: str, variables: dict[str, Any]) -> dict[str, Any]:
            if query is qw.OPEN_PRS_QUERY:
                calls["n"] += 1
                if variables["name"] == "app":
                    raise qw.ApiError("POST /graphql: HTTP 502")
            return real(query, variables)

        f.graphql = flaky  # type: ignore[method-assign]
        status, _, _ = run(f)
        self.assertEqual((status, calls["n"]), (1, 2))


class Config(unittest.TestCase):
    def test_defaults_and_switches(self) -> None:
        self.assertEqual(qw.Config.from_env({}), qw.Config(["requeue"], set()))
        self.assertEqual(qw.Config.from_env({"QUEUE_WATCHER_DRY_RUN": "all"}).dry_run, {"requeue"})
        self.assertEqual(qw.Config.from_env({"QUEUE_WATCHER_DRY_RUN": "true"}).dry_run, {"requeue"})
        self.assertEqual(qw.Config.from_env({"QUEUE_WATCHER_DRY_RUN": "requeue"}).dry_run, {"requeue"})
        self.assertEqual(qw.Config.from_env({"QUEUE_WATCHER_DRY_RUN": "false"}).dry_run, set())
        with self.assertRaises(ValueError):
            qw.Config.from_env({"QUEUE_WATCHER_MODULES": "requeue,nope"})
        with self.assertRaises(ValueError):
            qw.Config.from_env({"QUEUE_WATCHER_DRY_RUN": "nope"})


class SelfCheck(unittest.TestCase):
    NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    WF = "/repos/octo/.github/actions/workflows/queue-watcher.yml"
    BOT = {"login": "github-actions[bot]", "type": "Bot"}

    def a_run(self, minutes_ago: int, title: Any = "Queue watcher: live", event: str = "workflow_dispatch") -> dict[str, Any]:
        at = (self.NOW - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"display_title": title, "event": event, "head_branch": "main", "updated_at": at, "created_at": at, "html_url": "https://x/1"}

    def fake(self, state: str = "active", finished: str | None = "2026-12-08T11:40:00Z",
             issues: list[dict[str, Any]] | None = None) -> Any:
        class F:
            def __init__(s) -> None:
                s.posts: list[tuple[str, dict[str, Any]]] = []
                s.patches: list[tuple[str, dict[str, Any]]] = []
                s.gets: list[str] = []
                s.runs = [dict(self.a_run(0), updated_at=finished, created_at=finished)] if finished else []

            def get(s, path: str) -> Any:
                if path.startswith("/orgs/octo/repos"):
                    return [{"name": n, "full_name": f"octo/{n}", "default_branch": "main"}
                            for n in ("a", "b", "c")] + [{"name": "z", "full_name": "octo/z", "archived": True}]
                if "/rules/branches/" in path:
                    return [{"type": "merge_queue"}] if path.split("/")[3] in ("a", "b") else []
                if path.startswith(self.WF + "/runs"):
                    s.gets.append(path)
                    q = {k: v[0] for k, v in urllib.parse.parse_qs(path.partition("?")[2]).items()}
                    size, page = int(q["per_page"]), int(q.get("page", "1"))
                    found = [r for r in s.runs if q.get("event") in (None, r["event"])
                             and q.get("branch") in (None, r["head_branch"])]
                    return {"workflow_runs": found[(page - 1) * size:page * size]}
                if path == self.WF:
                    return {"state": state}
                return issues or []

            def post(s, path: str, body: dict[str, Any]) -> Any:
                s.posts.append((path, body))

            def patch(s, path: str, body: dict[str, Any]) -> Any:
                s.patches.append((path, body))

        return F()

    def go(self, f: Any, listed: list[str] | None = None) -> int:
        return sc.run(f, "octo/.github", "queue-watcher.yml", 60, self.NOW, out=lambda _: None, listed=listed)

    def seen(self, *runs: dict[str, Any]) -> tuple[int, str, Any]:
        """(exit status, first text written, the API) for these runs, newest first."""
        f = self.fake()
        f.runs = list(runs)
        status = self.go(f)
        return status, f.posts[0][1]["body"] if f.posts else "", f

    def test_a_dispatched_live_run_counts_however_old_the_scheduled_one_is(self) -> None:
        for event in ("workflow_dispatch", "schedule"):
            status, _, f = self.seen(self.a_run(5, event=event), self.a_run(500, event="schedule"))
            self.assertEqual((status, f.posts), (0, []), event)

    def test_a_dry_run_never_counts(self) -> None:
        status, text, _ = self.seen(self.a_run(5, sc.DRY_TITLE), self.a_run(500, event="schedule"))
        self.assertEqual(status, 1)
        self.assertIn("500 minutes ago", text)
        self.assertIn("Newer successful runs that do not count: 1 dry run, 0 that do not say", text)
        self.assertEqual(self.seen(self.a_run(5, sc.DRY_TITLE))[0], 1)

    def test_a_rerun_does_not_make_an_old_run_new(self) -> None:
        """A re-run renews `updated_at`; the watcher has not run since `created_at`."""
        rerun = dict(self.a_run(180), updated_at=self.a_run(5)["updated_at"])
        status, text, _ = self.seen(rerun)
        self.assertEqual(status, 1)
        self.assertIn("started 180 minutes ago", text)

    def test_a_run_of_another_branch_does_not_count(self) -> None:
        status, text, _ = self.seen(dict(self.a_run(5), head_branch="try-it"), self.a_run(180))
        self.assertEqual(status, 1)
        self.assertIn("180 minutes ago", text)

    def test_a_scheduled_dry_run_does_not_count_either(self) -> None:
        self.assertEqual(self.seen(self.a_run(5, sc.DRY_TITLE, event="schedule"))[0], 1)

    def test_a_run_whose_mode_cannot_be_read_does_not_count(self) -> None:
        for title in ("Queue watcher", "", None, "queue watcher: live", "Queue watcher: live ", "Queue watcher: ", 7):
            status, text, _ = self.seen(self.a_run(5, title))
            self.assertEqual(status, 1, title)
            self.assertIn("0 dry runs, 1 that does not say", text)
        nameless = self.a_run(5)
        del nameless["display_title"]
        self.assertEqual(self.seen(nameless)[0], 1)

    def test_just_after_the_run_name_is_added(self) -> None:
        """Runs from before it have no mode: not healthy, and the text says what to do.
        The first live run after it is enough."""
        before = [self.a_run(m, "Queue watcher") for m in range(3, 60, 5)]
        status, text, _ = self.seen(*before)
        self.assertEqual(status, 1)
        self.assertIn("has no successful live run", text)
        self.assertIn("start this check again once a live run has finished", text)
        self.assertEqual(self.seen(self.a_run(1), *before)[0], 0)

    def test_many_dry_runs_first_are_read_past(self) -> None:
        status, _, f = self.seen(*[self.a_run(1, sc.DRY_TITLE)] * 250, self.a_run(20))
        self.assertEqual((status, len(f.gets)), (0, 3))

    def test_the_search_is_bounded(self) -> None:
        status, text, f = self.seen(*[self.a_run(1, sc.DRY_TITLE)] * 1200, self.a_run(20))
        self.assertEqual((status, len(f.gets)), (1, sc.MAX_RUN_PAGES))
        self.assertIn("1000 dry runs", text)

    def test_an_unexpected_answer_is_no_verdict(self) -> None:
        f = self.fake(issues=[{"number": 5, "body": sc.MARK, "user": self.BOT}])
        get = f.get
        f.get = lambda path: {"message": "?"} if "/runs?" in path else get(path)
        self.assertEqual((self.go(f), f.posts, f.patches), (1, [], []))

    def test_the_readme_example_looks_for_the_same_title(self) -> None:
        text = (HERE / "README.md").read_text()
        self.assertIn(f'select(.display_title == "{sc.LIVE_TITLE}")', text)
        self.assertIn("/runs?branch=main&status=success&per_page=100&page=$page", text)
        self.assertIn("[0].created_at", text)
        self.assertNotIn("updated_at", text)
        self.assertNotIn("event=schedule", text)

    @unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
    def test_the_readme_example_answers_like_the_self_check(self) -> None:
        """Runs the example with a `gh` that serves the pages from files."""
        block = re.search(r"```yaml\n(.*?)```", (HERE / "README.md").read_text(), re.S)
        assert block
        script = textwrap.dedent(block[1].split("run: |\n", 1)[1])
        now = datetime.now(timezone.utc)

        def a_run(minutes_ago: int, title: str) -> dict[str, str]:
            return {"display_title": title, "created_at": (now - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")}

        dry, live = a_run(1, sc.DRY_TITLE), a_run(20, sc.LIVE_TITLE)
        for name, state, runs, status, said, pages in (
            ("live first", "active", [live], 0, "started 20 minutes ago", 1),
            ("behind 250 dry runs", "active", [dry] * 250 + [live], 0, "started 20 minutes ago", 3),
            ("too old", "active", [a_run(180, sc.LIVE_TITLE)], 1, "::error::", 1),
            ("no run", "active", [], 1, "has no successful live run", 1),
            ("only dry runs", "active", [dry] * 100, 1, "has no successful live run", 2),
            ("past the limit", "active", [dry] * 1100 + [live], 1, "has no successful live run", sc.MAX_RUN_PAGES),
            ("disabled", "disabled_manually", [live], 1, "is disabled_manually", 0),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                for page in range(1, 13):
                    (Path(d) / f"{page}.json").write_text(json.dumps({"workflow_runs": runs[(page - 1) * 100:page * 100]}))
                gh = Path(d) / "gh"
                gh.write_text(f'#!/bin/bash\ncase "$2" in\n  *page=*) echo x >> "{d}/calls"; cat "{d}/${{2##*page=}}.json" ;;\n'
                              f"  *) echo {state} ;;\nesac\n")
                gh.chmod(0o755)
                r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=60,
                                   env={"PATH": f"{d}:{os.environ['PATH']}", "OWNER": "octo"})
                calls = Path(d) / "calls"
                self.assertEqual((r.returncode, r.stderr), (status, ""), r.stdout)
                self.assertIn(said, r.stdout)
                self.assertNotRegex(r.stdout, r"\d{7} minutes")  # never an age since 1970
                self.assertEqual(len(calls.read_text().split()) if calls.exists() else 0, pages)

    def test_someone_elses_issue_with_the_marker_is_not_touched(self) -> None:
        f = self.fake(finished="2026-12-08T09:00:00Z", issues=[{"number": 4, "body": sc.MARK, "user": {"login": "mallory", "type": "User"}}])
        self.assertEqual(self.go(f), 1)
        self.assertEqual(f.posts[0][0], "/repos/octo/.github/issues")

    def test_not_set_up_yet_passes_quietly(self) -> None:
        f = self.fake(finished=None)
        self.assertEqual(sc.run(f, "octo/.github", "queue-watcher.yml", 60, self.NOW, out=lambda _: None,
                                listed=["x"], configured=False), 0)
        self.assertEqual(f.posts, [])

    def test_variable_removed_after_it_ran_is_reported(self) -> None:
        f = self.fake()
        self.assertEqual(sc.run(f, "octo/.github", "queue-watcher.yml", 60, self.NOW, out=lambda _: None,
                                configured=False), 1)
        self.assertIn("QUEUE_WATCHER_CLIENT_ID is not set", f.posts[0][1]["body"])

    def test_list_matches_the_organization(self) -> None:
        f = self.fake()
        self.assertEqual(self.go(f, listed=["a", "b"]), 0)

    def test_list_drift_is_reported(self) -> None:
        f = self.fake()
        self.assertEqual(self.go(f, listed=["b", "c"]), 1)
        body = f.posts[0][1]["body"]
        self.assertIn("Not in repos.txt, but has a merge queue: a.", body)
        self.assertIn("In repos.txt, but has no merge queue (or is not public): c.", body)

    def test_drift_and_a_stale_watcher_are_both_reported(self) -> None:
        f = self.fake(finished="2026-12-08T09:00:00Z")
        self.assertEqual(self.go(f, listed=["a"]), 1)
        body = f.posts[0][1]["body"]
        self.assertIn("180 minutes ago", body)
        self.assertIn("has a merge queue: b", body)

    def test_healthy(self) -> None:
        f = self.fake()
        self.assertEqual(self.go(f), 0)
        self.assertEqual(f.posts, [])

    def test_stale_opens_an_issue(self) -> None:
        f = self.fake(finished="2026-12-08T09:00:00Z")
        self.assertEqual(self.go(f), 1)
        ((path, body),) = f.posts
        self.assertEqual(path, "/repos/octo/.github/issues")
        self.assertIn("180 minutes ago", body["body"])

    def test_disabled_comments_on_the_open_issue(self) -> None:
        f = self.fake(state="disabled_inactivity", issues=[{"number": 5, "body": sc.MARK, "user": self.BOT}])
        self.assertEqual(self.go(f), 1)
        self.assertEqual(f.posts[0][0], "/repos/octo/.github/issues/5/comments")

    def test_no_successful_run(self) -> None:
        self.assertEqual(self.go(self.fake(finished=None)), 1)

    def test_recovery_closes_the_issue(self) -> None:
        f = self.fake(issues=[{"number": 4, "body": sc.MARK, "user": {"login": "mallory", "type": "User"}},
                              {"number": 5, "body": sc.MARK, "user": self.BOT},
                              {"number": 6, "body": sc.MARK, "user": self.BOT, "pull_request": {}}])
        self.assertEqual(self.go(f), 0)
        self.assertEqual(f.patches, [("/repos/octo/.github/issues/5", {"state": "closed", "state_reason": "completed"})])

    def test_api_error_fails(self) -> None:
        f = self.fake()

        def boom(path: str) -> Any:
            raise qw.ApiError("GET x: HTTP 500")

        f.get = boom
        self.assertEqual(self.go(f), 1)


WORKFLOW = HERE.parent / "workflows" / "queue-watcher.yml"


# The watcher's own self-test step checks out this directory alone; CI has the whole tree.
@unittest.skipUnless(WORKFLOW.exists(), "the workflow is not checked out")
class Workflow(unittest.TestCase):
    """The workflow keeps the token minimal and pins its actions."""

    def test_pins_and_permissions(self) -> None:
        text = WORKFLOW.read_text()
        self.assertIn("permissions: {}", text)
        for line in text.splitlines():
            if "uses:" in line:
                self.assertRegex(line, r"@[0-9a-f]{40} # v\d")
        self.assertNotIn("secrets: inherit", text)
        self.assertIn("cron: '*/5 * * * *'", text)

    def test_the_run_name_says_the_mode(self) -> None:
        """What the self-check reads. `live` is said only for a schedule, or a dispatch
        with `dry_run` off, and only for a variable value that queue_watcher.py reads as
        no dry run; everything else says `dry run`."""
        text = WORKFLOW.read_text()
        name = re.search(r"\nrun-name: >-\n((?:  .*\n)+)", text)
        assert name
        line = " ".join(name[1].split())
        self.assertEqual(line, (
            "Queue watcher: ${{ (github.event_name == 'schedule' || "
            "(github.event_name == 'workflow_dispatch' && format('{0}', inputs.dry_run) == 'false')) && "
            "contains(fromJSON('[\"\", \"false\", \"0\", \"no\", \"none\"]'), format('{0}', vars.QUEUE_WATCHER_DRY_RUN)) "
            "&& 'live' || 'dry run' }}"))
        self.assertEqual((sc.LIVE_TITLE, sc.DRY_TITLE), ("Queue watcher: live", "Queue watcher: dry run"))
        # The step reads the input the same way: only a `false` is no dry run.
        self.assertIn("\n          DISPATCH_DRY_RUN: ${{ github.event_name != 'schedule' && "
                      "format('{0}', inputs.dry_run) != 'false' }}\n", text)

    def test_the_run_name_and_the_code_agree_on_the_variable(self) -> None:
        """`contains` in an expression ignores letter case and trims nothing."""
        listed = json.loads(re.search(r"fromJSON\('(.*?)'\)", WORKFLOW.read_text())[1])  # type: ignore[index]
        self.assertEqual(sorted(listed), sorted(qw.NO_DRY_RUN))
        for value, live in (
            ("", True), ("false", True), ("False", True), ("FALSE", True), ("0", True), ("no", True), ("NO", True),
            ("none", True), ("None", True),
            (" ", False), (" false ", False), ("false ", False), ("\tno", False), ("none\n", False), (" 0", False),
            (",", False), (" , ", False),
            ("all", False), ("ALL", False), (" all ", False), ("true", False), ("True", False), ("1", False),
            ("yes", False), ("requeue", False), (" requeue ", False), ("Requeue,", False),
        ):
            with self.subTest(value=value):
                self.assertEqual(value.lower() in listed, live)
                dry = qw.Config.from_env({"QUEUE_WATCHER_DRY_RUN": value}).dry_run
                self.assertEqual(dry, set() if live else {"requeue"})

    def test_one_run_at_a_time(self) -> None:
        """What keeps two runs from both posting a notice, or both planning a re-queue."""
        self.assertIn("\nconcurrency:\n  group: queue-watcher\n  cancel-in-progress: false\n", WORKFLOW.read_text())

    @staticmethod
    def mints(text: str) -> list[tuple[str, str, list[str]]]:
        """(job, step id, sorted permission lines) of every App token mint, in order."""
        found: list[tuple[str, str, list[str]]] = []
        job, step_id, perms, inside = "", "", [], False
        for line in text.splitlines() + ["  end:"]:
            stripped = line.strip()
            if inside and (stripped.startswith("- ") or (line.startswith("  ") and not line.startswith("   "))):
                found.append((job, step_id, sorted(perms)))
                inside, perms = False, []
            if line.startswith("  ") and not line.startswith("   ") and stripped.endswith(":"):
                job = stripped[:-1]
            if stripped.startswith("- ") or stripped.startswith("id:"):
                if stripped.startswith("- "):
                    step_id = ""
                if stripped.startswith("id:"):
                    step_id = stripped[3:].strip()
            if "uses: actions/create-github-app-token@" in stripped:
                inside = True
            elif inside and stripped.startswith("permission-"):
                perms.append(stripped.split("#")[0].strip())
        return found

    def test_token_permissions(self) -> None:
        """Two tokens. The watch job's cannot queue a pull request; the requeue job's is
        the only one with Contents: write, and only for the one mutation."""
        text = WORKFLOW.read_text()
        self.assertEqual(self.mints(text), [
            ("watch", "app", [
                "permission-actions: read",
                "permission-checks: read",
                "permission-contents: read",
                "permission-metadata: read",
                "permission-pull-requests: write",
            ]),
            ("requeue", "requeue-token", [
                "permission-contents: write",
                "permission-merge-queues: write",
                "permission-pull-requests: write",
            ]),
        ])
        self.assertEqual(text.count("permission-contents: write"), 1)

    def test_the_write_token_is_used_by_the_one_mutation_step_alone(self) -> None:
        text = WORKFLOW.read_text()
        requeue = text[text.index("\n  requeue:\n"):]
        # Its token reaches exactly one step, and that step runs enqueue.py and nothing else.
        self.assertEqual(text.count("steps.requeue-token.outputs.token"), 1)
        step = requeue[requeue.index("steps.requeue-token.outputs.token"):]
        self.assertEqual([x.strip() for x in step.splitlines() if x.strip().startswith("run:")],
                         ["run: python3 -I -B .github/queue-watcher/enqueue.py"])
        self.assertEqual(step.count("- name:"), 0)  # the last step of the job
        # Scoped to the one repository of the planned pull request, after the plan exists.
        self.assertIn("repositories: ${{ matrix.repo }}", requeue)
        self.assertIn("include: ${{ fromJSON(needs.watch.outputs.requeue) }}", requeue)
        self.assertIn("needs.watch.outputs.requeue != '[]'", requeue)


if __name__ == "__main__":
    unittest.main()
