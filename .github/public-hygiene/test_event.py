"""Tests for event.py, with a fake GitHub API: which texts it reads, the one comment it
keeps, the exit status, and that the matched text never reaches the log, the step
summary or the comment. Every planted value is synthetic."""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import event  # noqa: E402

REPO = "octo/app"
BAD_IP = "34.120.7.9"
BAD_REF = "GitLab #7, note 1234509876"
BAD_PATH = "/home/ops/wt/notes.md"
SECRETS = (BAD_IP, BAD_REF, BAD_PATH, "1234509876", "/home/ops")
HTML = "https://github.com/octo/app"
BASE_SHA = "b" * 40
HEAD_SHA = "c" * 40


def user(login: str = "author", kind: str = "User") -> dict[str, Any]:
    return {"login": login, "type": kind}


def own_comment(cid: int, body: str) -> dict[str, Any]:
    return {"id": cid, "node_id": f"IC_{cid}", "body": body, "user": user("github-actions[bot]", "Bot"), "html_url": f"{HTML}/pull/7#issuecomment-{cid}"}


def commit(sha: str, message: str, author: dict[str, Any] | None, email: str = "dev@example.org") -> dict[str, Any]:
    """A pull request's commit as the API lists it: `author` is the account GitHub takes
    the commit's author address for, or None."""
    return {"sha": sha, "html_url": f"{HTML}/commit/{sha}", "author": author, "commit": {"message": message, "author": {"email": email}, "committer": {"email": "noreply@github.com"}}}


class FakeApi:
    def __init__(self, number: int = 7, is_pr: bool = True, **parts: Any) -> None:
        self.number = number
        self.issue = parts.get(
            "issue",
            {"id": 1, "title": "Fix", "body": "A clean body.", "user": user(), "author_association": "MEMBER", "html_url": f"{HTML}/pull/{number}"},
        )
        if is_pr:
            self.issue.setdefault("pull_request", {})
        self.comments: list[dict[str, Any]] = parts.get("comments", [])
        self.reviews: list[dict[str, Any]] = parts.get("reviews", [])
        self.review_comments: list[dict[str, Any]] = parts.get("review_comments", [])
        self.commits: list[dict[str, Any]] = parts.get("commits", [])
        self.discussion: dict[str, Any] | None = parts.get("discussion")
        self.pr_commits: int | None = parts.get("pr_commits")
        # The pull request's base and head, and the compare API's pages for that range
        # (None: every commit on one page, as `commits` holds them).
        self.base_sha: str = parts.get("base_sha", BASE_SHA)
        self.head_sha: str = parts.get("head_sha", HEAD_SHA)
        self.compare_pages: list[dict[str, Any]] | None = parts.get("compare_pages")
        self.compare_calls: list[str] = []
        self.permissions: dict[str, str] = parts.get("permissions", {})
        self.annotations: list[dict[str, Any]] = parts.get("annotations", [])
        self.fail_reads = parts.get("fail_reads", False)
        self.fail_writes = parts.get("fail_writes", False)
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.patches: list[tuple[str, dict[str, Any]]] = []
        self.mutations: list[dict[str, Any]] = []

    def _check_read(self) -> None:
        if self.fail_reads:
            raise event.ApiError("GET /x: HTTP 403", 403)

    def get(self, path: str) -> Any:
        self._check_read()
        if path.startswith(f"/repos/{REPO}/collaborators/"):
            login = path.split("/")[-2]
            if self.permissions.get(login) == "error":
                raise event.ApiError("GET x: HTTP 403", 403)
            return {"permission": self.permissions.get(login, "read")}
        if path == f"/repos/{REPO}/pulls/{self.number}":
            return {
                "commits": len(self.commits) if self.pr_commits is None else self.pr_commits,
                "base": {"sha": self.base_sha},
                "head": {"sha": self.head_sha},
            }
        assert path == f"/repos/{REPO}/issues/{self.number}", path
        return self.issue

    def get_all(self, path: str, max_pages: int = event.MAX_PAGES) -> list[Any]:
        self._check_read()
        table = {
            f"/repos/{REPO}/issues/{self.number}/comments": self.comments,
            f"/repos/{REPO}/pulls/{self.number}/reviews": self.reviews,
            f"/repos/{REPO}/pulls/{self.number}/comments": self.review_comments,
            # The API lists at most 250 commits of a pull request.
            f"/repos/{REPO}/pulls/{self.number}/commits": self.commits[:250],
        }
        return table[path]

    def get_pages(self, path: str, max_pages: int = event.MAX_PAGES) -> list[Any]:
        self._check_read()
        assert path == f"/repos/{REPO}/compare/{self.base_sha}...{self.head_sha}", path
        self.compare_calls.append(path)
        if self.compare_pages is not None:
            return self.compare_pages
        return [{"total_commits": len(self.commits), "commits": self.commits}]

    def post(self, path: str, body: dict[str, Any]) -> Any:
        if self.fail_writes:
            raise event.ApiError(f"POST {path}: HTTP 403", 403)
        self.posts.append((path, body))
        return {}

    def patch(self, path: str, body: dict[str, Any]) -> Any:
        if self.fail_writes:
            raise event.ApiError(f"PATCH {path}: HTTP 403", 403)
        self.patches.append((path, body))
        return {}

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if query.lstrip().startswith("mutation"):
            if self.fail_writes:
                raise event.ApiError("POST /graphql: HTTP 403", 403)
            self.mutations.append({"query": query, **variables})
            return {}
        self._check_read()
        if "nodes(ids" in query:
            return {"nodes": [n for n in self.annotations if n.get("id") in variables["ids"]]}
        return {"repository": {"discussion": self.discussion}}


class Runner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.summary = Path(self.tmp.name) / "summary.md"

    def run_event(self, name: str, payload: dict[str, Any], api: FakeApi, **env: str) -> tuple[int, str]:
        path = Path(self.tmp.name) / "event.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        full = {
            "GITHUB_EVENT_NAME": name,
            "GITHUB_EVENT_PATH": str(path),
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_STEP_SUMMARY": str(self.summary),
            **env,
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            status = event.run(full, api)
        return status, out.getvalue()

    def assert_no_echo(self, api: FakeApi, log: str) -> None:
        written = [b["body"] for _, b in api.posts + api.patches] + [m.get("body", "") for m in api.mutations]
        summary = self.summary.read_text(encoding="utf-8") if self.summary.exists() else ""
        for blob in [log, summary, *written]:
            for secret in SECRETS:
                self.assertNotIn(secret, blob)


def pr_payload(body: str = "A clean body.", title: str = "Fix", login: str = "author", kind: str = "User", action: str = "edited", **extra: Any) -> dict[str, Any]:
    pr = {"id": 99, "number": 7, "title": title, "body": body, "user": user(login, kind), "author_association": "MEMBER", "html_url": f"{HTML}/pull/7"}
    return {"action": action, "pull_request": pr, "sender": user(login, kind), **extra}


class PullRequestEvents(Runner):
    def test_clean_pull_request_passes_without_a_comment(self) -> None:
        api = FakeApi()
        status, _ = self.run_event("pull_request", pr_payload(), api)
        self.assertEqual(status, 0)
        self.assertEqual(api.posts + api.patches, [])
        self.assertIn("No findings.", self.summary.read_text())

    def test_bad_description_fails_and_posts_one_comment(self) -> None:
        api = FakeApi()
        body = f"Deployed from {BAD_IP}. Approved ({BAD_REF}). Notes in {BAD_PATH}."
        status, log = self.run_event("pull_request", pr_payload(body), api)
        self.assertEqual(status, 1)
        self.assertEqual(len(api.posts), 1)
        path, comment = api.posts[0]
        self.assertEqual(path, f"/repos/{REPO}/issues/7/comments")
        for rule_id in ("ip-address", "private-reference", "private-path"):
            self.assertIn(f"`{rule_id}`", comment["body"])
            self.assertIn(rule_id, log)
        self.assertTrue(comment["body"].startswith(event.MARKER))
        self.assertIn(f"[The pull request description]({HTML}/pull/7)", comment["body"])
        self.assert_no_echo(api, log)

    def test_a_bad_title_is_named_as_the_title(self) -> None:
        api = FakeApi()
        status, _ = self.run_event("pull_request", pr_payload(title=f"Hotfix for {BAD_IP}"), api)
        self.assertEqual(status, 1)
        body = api.posts[0][1]["body"]
        self.assertIn("[The pull request title]", body)
        self.assertIn("only GitHub Support can remove", body)

    def test_a_renamed_title_is_checked_as_it_is_now(self) -> None:
        api = FakeApi()
        payload = pr_payload(title="Fix the dialler", changes={"title": {"from": f"Fix {BAD_IP}"}})
        status, log = self.run_event("pull_request", payload, api)
        self.assertEqual(status, 0)
        self.assert_no_echo(api, log)

    def test_a_token_finding_says_revoke_first(self) -> None:
        api = FakeApi()
        token = "gh" + "p_" + "".join("abcdefghij0123456789"[(i * 7) % 20] for i in range(36))
        status, log = self.run_event("pull_request", pr_payload(f"token {token}"), api)
        self.assertEqual(status, 1)
        self.assertIn("revoke or rotate it first", api.posts[0][1]["body"])
        self.assertNotIn(token, log)

    def test_payload_description_wins_over_a_stale_listing(self) -> None:
        stale = {"id": 1, "title": "Fix", "body": f"old {BAD_IP}", "user": user(), "html_url": f"{HTML}/pull/7", "pull_request": {}}
        api = FakeApi(issue=stale)
        status, _ = self.run_event("pull_request", pr_payload("Fixed now."), api)
        self.assertEqual(status, 0)

    def test_existing_comment_is_updated_not_duplicated(self) -> None:
        api = FakeApi(comments=[own_comment(55, event.MARKER + "\nold")])
        status, log = self.run_event("pull_request", pr_payload(f"at {BAD_IP}"), api)
        self.assertEqual(status, 1)
        self.assertEqual(api.posts, [])
        self.assertEqual(api.patches[0][0], f"/repos/{REPO}/issues/comments/55")
        self.assert_no_echo(api, log)

    def test_current_comment_is_left_alone(self) -> None:
        api = FakeApi()
        self.run_event("pull_request", pr_payload(f"at {BAD_IP}"), api)
        body = api.posts[0][1]["body"]
        api2 = FakeApi(comments=[own_comment(55, body)])
        status, log = self.run_event("pull_request", pr_payload(f"at {BAD_IP}"), api2)
        self.assertEqual(status, 1)
        self.assertEqual(api2.posts + api2.patches, [])
        self.assertIn("already current", log)

    def test_fixed_thread_marks_the_comment_resolved(self) -> None:
        api = FakeApi(comments=[own_comment(55, event.MARKER + "\nfindings")])
        status, _ = self.run_event("pull_request", pr_payload(), api)
        self.assertEqual(status, 0)
        self.assertIn("any more", api.patches[0][1]["body"])

    def test_a_marker_from_someone_else_is_not_ours(self) -> None:
        impostor = {"id": 56, "body": event.MARKER + " hi", "user": user("mallory"), "author_association": "NONE", "html_url": f"{HTML}/pull/7#issuecomment-56"}
        api = FakeApi(comments=[impostor])
        status, _ = self.run_event("pull_request", pr_payload(f"at {BAD_IP}"), api)
        self.assertEqual(status, 1)
        self.assertEqual(len(api.posts), 1)
        self.assertEqual(api.patches, [])

    def test_whole_thread_is_checked_commits_included(self) -> None:
        api = FakeApi(
            reviews=[{"id": 3, "body": f"see {BAD_PATH}", "user": user(), "author_association": "MEMBER", "html_url": f"{HTML}/pull/7#pullrequestreview-3"}],
            review_comments=[{"id": 4, "body": "fine", "user": user(), "html_url": f"{HTML}/pull/7#discussion_r4"}],
            commits=[
                {"sha": "a1", "html_url": f"{HTML}/commit/a1", "author": user(), "commit": {"message": f"fix: per {BAD_REF}", "author": {"email": "dev@example.org"}, "committer": {"email": "noreply@github.com"}}},
                {"sha": "a2", "html_url": f"{HTML}/commit/a2", "author": user(), "commit": {"message": "clean", "author": {"email": "pat@" + "distronode" + ".com"}, "committer": {"email": "noreply@github.com"}}},
                {"sha": "a3", "html_url": f"{HTML}/commit/a3", "author": user("dependabot[bot]", "Bot"), "commit": {"message": f"bump from {BAD_IP}", "author": {"email": "x@users.noreply.github.com"}, "committer": {"email": "noreply@github.com"}}},
            ],
        )
        status, log = self.run_event("pull_request", pr_payload(), api)
        self.assertEqual(status, 1)
        self.assertIn("Finding in a review: private-path", log)
        self.assertIn("Finding in a commit message: private-reference", log)
        self.assertIn("Finding in a commit message: internal-email", log)
        # A commit in a person's pull request is checked whoever it names as its author.
        self.assertEqual(log.count("Finding in a commit message"), 3)
        body = api.posts[0][1]["body"]
        self.assertIn("[A review](", body)
        self.assertIn(f"[A commit message]({HTML}/commit/a1)", body)
        self.assertIn("force-push the branch", body)
        self.assert_no_echo(api, log)

    def run_commit(self, pr_login: str, association: str, commit_author: dict[str, Any] | None, pr_kind: str = "User", **parts: Any) -> tuple[int, str]:
        """One pull request with one commit whose message names BAD_IP."""
        issue = {"id": 1, "title": "Fix", "body": "A clean body.", "user": user(pr_login, pr_kind), "author_association": association, "html_url": f"{HTML}/pull/7"}
        found = commit("a1", f"fix: reach {BAD_IP}", commit_author)
        payload = pr_payload(login=pr_login, kind=pr_kind, action="synchronize")
        payload["pull_request"]["author_association"] = association
        return self.run_event("pull_request", payload, FakeApi(issue=issue, commits=[found], **parts))

    def test_a_commit_is_held_to_its_pull_request_authors_rules(self) -> None:
        # Whoever the commit names: someone with no access here, the author, nobody GitHub knows.
        for author in (user("someone"), user("pat"), None):
            status, log = self.run_commit("pat", "CONTRIBUTOR", author, permissions={"pat": "write"})
            self.assertEqual(status, 1, author)
            self.assertIn("Finding in a commit message: ip-address", log)
        for author in (user("someone"), user("reporter"), user("dependabot[bot]", "Bot"), None):
            status, _ = self.run_commit("reporter", "CONTRIBUTOR", author, permissions={"reporter": "read"})
            self.assertEqual(status, 0, author)

    def test_a_members_commit_in_an_outsiders_pull_request_is_held_to_every_rule(self) -> None:
        status, log = self.run_commit("reporter", "CONTRIBUTOR", user("pat"), permissions={"pat": "write", "reporter": "read"})
        self.assertEqual(status, 1)
        self.assertIn("Finding in a commit message: ip-address", log)

    def test_a_credential_in_an_outsiders_commit_is_still_found(self) -> None:
        token = "gh" + "p_" + "".join("abcdefghij0123456789"[(i * 7) % 20] for i in range(36))
        issue = {"id": 1, "title": "Fix", "body": "Clean.", "user": user("reporter"), "author_association": "NONE", "html_url": f"{HTML}/pull/7"}
        api = FakeApi(issue=issue, commits=[commit("a1", f"use {token}", user("someone"))])
        status, log = self.run_event("pull_request", pr_payload(login="reporter"), api)
        self.assertEqual(status, 1)
        self.assertNotIn(token, log)

    def test_a_dependency_bots_commit_is_skipped_only_in_its_own_pull_request(self) -> None:
        bot = user("dependabot[bot]", "Bot")
        status, _ = self.run_commit("dependabot[bot]", "NONE", bot, "Bot")
        self.assertEqual(status, 0)
        status, log = self.run_commit("dependabot[bot]", "NONE", user("pat"), "Bot")
        self.assertEqual(status, 1)
        self.assertIn("Finding in a commit message: ip-address", log)
        status, _ = self.run_commit("pat", "MEMBER", bot)
        self.assertEqual(status, 1)

    def test_an_ordinary_dependency_commit_in_a_persons_pull_request_is_clean(self) -> None:
        message = (
            "Bump actions/checkout from 6.0.1 to 7.0.1 in the actions group\n\n"
            "Bumps the actions group with 1 update: [actions/checkout](https://github.com/actions/checkout).\n\n"
            "- [Release notes](https://github.com/actions/checkout/releases)\n"
            "- [Commits](https://github.com/actions/checkout/compare/3d3c42e5aac5ba805825da76410c181273ba90b1...v7.0.1)\n\n"
            "---\nupdated-dependencies:\n- dependency-name: actions/checkout\n  dependency-version: 7.0.1\n"
            "  dependency-type: direct:production\n  update-type: version-update:semver-major\n...\n\n"
            "Signed-off-by: dependabot[bot] <support@github.com>"
        )
        bump = commit("a1", message, user("dependabot[bot]", "Bot"), email="49699333+dependabot[bot]@users.noreply.github.com")
        status, log = self.run_event("pull_request", pr_payload(), FakeApi(commits=[bump]))
        self.assertEqual(status, 0, log)

    def test_dependabot_text_is_skipped_unless_a_person_edited_it(self) -> None:
        api = FakeApi()
        payload = pr_payload(f"at {BAD_IP}", login="dependabot[bot]", kind="Bot", action="opened")
        status, _ = self.run_event("pull_request", payload, api)
        self.assertEqual(status, 0)
        payload["action"] = "edited"
        payload["sender"] = user("pat")
        status, _ = self.run_event("pull_request", payload, FakeApi())
        self.assertEqual(status, 1)
        status, _ = self.run_event("pull_request", pr_payload(f"at {BAD_IP}", login="dependabot[bot]", kind="User"), FakeApi())
        self.assertEqual(status, 1)

    def test_other_bots_are_checked(self) -> None:
        bot = {"id": 9, "node_id": "IC_9", "body": f"from {BAD_IP}", "user": user("some-ci[bot]", "Bot"), "author_association": "NONE", "html_url": f"{HTML}/pull/7#issuecomment-9"}
        status, _ = self.run_event("pull_request", pr_payload(), FakeApi(comments=[bot]))
        self.assertEqual(status, 1)

    def test_review_bots_are_skipped_but_people_replying_are_not(self) -> None:
        seer = {"id": 21, "body": f"e.g. `user@{BAD_IP}`", "user": user("sentry[bot]", "Bot"), "html_url": f"{HTML}/pull/7#discussion_r21"}
        copilot = {"id": 22, "body": f"see {BAD_PATH}", "user": user("Copilot", "Bot"), "html_url": f"{HTML}/pull/7#discussion_r22"}
        status, _ = self.run_event("pull_request", pr_payload(), FakeApi(review_comments=[seer, copilot]))
        self.assertEqual(status, 0)
        reply = {"id": 23, "body": f"fixed for {BAD_IP}", "user": user(), "author_association": "MEMBER", "html_url": f"{HTML}/pull/7#discussion_r23"}
        status, log = self.run_event("pull_request", pr_payload(), FakeApi(review_comments=[seer, copilot, reply]))
        self.assertEqual(status, 1)
        self.assertEqual(log.count("Finding in a review comment"), 1)

    def test_a_person_edit_to_a_skipped_bot_text_stays_red(self) -> None:
        # F3: the first run sees the edit in the payload; the next sees it as the last editor.
        bot = user("dependabot[bot]", "Bot")
        issue = {"id": 1, "node_id": "PR_1", "title": "Bump", "body": f"at {BAD_IP}", "user": bot, "author_association": "NONE", "html_url": f"{HTML}/pull/7", "pull_request": {}}
        editor = [{"id": "PR_1", "editor": {"login": "someone", "__typename": "User"}}]
        api = FakeApi(issue=dict(issue), annotations=editor)
        status, _ = self.run_event("pull_request", {"action": "edited", "pull_request": dict(issue, number=7), "sender": user("someone")}, api)
        self.assertEqual(status, 1)
        later = FakeApi(issue=dict(issue), comments=[own_comment(55, api.posts[0][1]["body"])], annotations=editor)
        status, _ = self.run_event("pull_request", {"action": "synchronize", "pull_request": dict(issue, number=7), "sender": bot}, later)
        self.assertEqual(status, 1)
        self.assertEqual(later.patches, [])  # never "resolved"
        # Without a person's edit it stays skipped.
        status, _ = self.run_event("pull_request", {"action": "synchronize", "pull_request": dict(issue, number=7), "sender": bot}, FakeApi(issue=dict(issue)))
        self.assertEqual(status, 0)

    def test_a_hidden_review_comment_is_skipped(self) -> None:
        # F8: REST shows `minimized` on issue comments only; the rest come from GraphQL.
        hidden = {"id": 31, "node_id": "RC_31", "body": f"from {BAD_IP}", "user": user(), "author_association": "MEMBER", "html_url": f"{HTML}/pull/7#discussion_r31"}
        api = FakeApi(review_comments=[hidden], annotations=[{"id": "RC_31", "isMinimized": True}])
        status, _ = self.run_event("pull_request", pr_payload(), api)
        self.assertEqual(status, 0)
        status, _ = self.run_event("pull_request", pr_payload(), FakeApi(review_comments=[hidden]))
        self.assertEqual(status, 1)

    def test_more_commits_than_listed_fails_closed(self) -> None:
        # F6: the compare API lists fewer commits than the pull request has.
        commits = [{"sha": "a1", "html_url": f"{HTML}/commit/a1", "author": user(), "commit": {"message": "clean", "author": {"email": "dev@example.org"}, "committer": {"email": "noreply@github.com"}}}]
        status, log = self.run_event("pull_request", pr_payload(), FakeApi(commits=commits, pr_commits=300))
        self.assertEqual(status, 2)
        self.assertIn("300 commits, 1 listed", log)

    @staticmethod
    def many_commits(n: int, bad_at: int | None = None) -> list[dict[str, Any]]:
        out = []
        for i in range(n):
            msg = f"fix: per {BAD_REF}" if i == bad_at else f"step {i}"
            out.append({"sha": f"{i:040x}", "html_url": f"{HTML}/commit/{i:040x}", "author": user(), "commit": {"message": msg, "author": {"email": "dev@example.org"}, "committer": {"email": "noreply@github.com"}}})
        return out

    def test_a_pull_request_over_250_commits_is_read_in_full(self) -> None:
        # The pull request commits API stops at 250; the rest come from the compare API
        # for the same base and head, so a finding in commit 281 is still found.
        api = FakeApi(commits=self.many_commits(300, bad_at=280))
        status, log = self.run_event("pull_request", pr_payload(), api)
        self.assertEqual(status, 1)
        self.assertIn("Finding in a commit message: private-reference", log)
        self.assertEqual(len(api.compare_calls), 1)
        self.assert_no_echo(api, log)
        clean = FakeApi(commits=self.many_commits(300))
        status, log = self.run_event("pull_request", pr_payload(), clean)
        self.assertEqual(status, 0, log)
        self.assertIn("Checked 302 text(s)", log)

    def test_compare_pages_are_joined(self) -> None:
        commits = self.many_commits(300, bad_at=299)
        pages = [{"total_commits": 300, "commits": commits[i : i + 100]} for i in range(0, 300, 100)]
        status, log = self.run_event("pull_request", pr_payload(), FakeApi(commits=commits, compare_pages=pages))
        self.assertEqual(status, 1)
        self.assertIn("Finding in a commit message: private-reference", log)

    def test_a_pull_request_that_moves_while_listed_fails_closed(self) -> None:
        # The count and head are read again after the listing: a push in between (250 to
        # 251 commits, or a new head) could otherwise pass on a stale count.
        commits = self.many_commits(250)
        for change in ({"pr_commits": 251}, {"head_sha": "d" * 40}):
            with self.subTest(change=change):
                api = FakeApi(commits=commits)
                reads = {"n": 0}
                original = api.get

                def get(path: str, api: FakeApi = api, change: dict[str, Any] = change) -> Any:
                    if path == f"/repos/{REPO}/pulls/{api.number}":
                        reads["n"] += 1
                        if reads["n"] > 1:
                            for k, v in change.items():
                                setattr(api, k, v)
                    return original(path)

                api.get = get  # type: ignore[method-assign]
                reads["n"] = 0
                status, log = self.run_event("pull_request", pr_payload(), api)
                self.assertEqual(status, 2, log)
                self.assertIn("changed while its commits were listed", log)

    def test_up_to_250_commits_need_no_compare(self) -> None:
        api = FakeApi(commits=self.many_commits(250, bad_at=249))
        status, _ = self.run_event("pull_request", pr_payload(), api)
        self.assertEqual(status, 1)
        self.assertEqual(api.compare_calls, [])

    def test_an_incomplete_compare_fails_closed(self) -> None:
        commits = self.many_commits(300)
        cases = {
            # The compare says it has more than it listed.
            "short": [{"total_commits": 301, "commits": commits}],
            # Pages that disagree on the total.
            "disagree": [{"total_commits": 300, "commits": commits[:150]}, {"total_commits": 299, "commits": commits[150:]}],
            # A commit listed twice stands in for one never listed.
            "repeat": [{"total_commits": 300, "commits": commits[:299] + commits[:1]}],
            # Not a compare page at all.
            "shape": [{"commits": commits}],
            "not a list": [{"total_commits": 300, "commits": {"a": 1}}],
        }
        for name, pages in cases.items():
            with self.subTest(case=name):
                status, log = self.run_event("pull_request", pr_payload(), FakeApi(commits=commits, compare_pages=pages))
                self.assertEqual(status, 2, log)
                self.assertIn("could not be read in full", log)

    def test_a_bad_base_or_head_fails_closed(self) -> None:
        commits = self.many_commits(300)
        for parts in ({"base_sha": "main"}, {"head_sha": "c" * 39}, {"head_sha": "../x" + "c" * 36}, {"base_sha": ""}):
            with self.subTest(parts=parts):
                api = FakeApi(commits=commits, **parts)
                api.get_pages = mock.Mock(side_effect=AssertionError("no compare for a bad sha"))  # type: ignore[method-assign]
                status, log = self.run_event("pull_request", pr_payload(), api)
                self.assertEqual(status, 2, log)
                self.assertIn("base or head", log)

    def test_a_truncated_text_fails_closed(self) -> None:
        # F4
        msg = "x " * 75_001 + "from 10.20.30.40"
        commits = [{"sha": "a1", "html_url": f"{HTML}/commit/a1", "author": user(), "commit": {"message": msg, "author": {"email": "dev@example.org"}, "committer": {"email": "noreply@github.com"}}}]
        status, log = self.run_event("pull_request", pr_payload(), FakeApi(commits=commits))
        self.assertIn("only the start was checked", log)
        self.assertEqual(status, 2)

    def test_a_review_bot_pull_request_is_checked(self) -> None:
        # F9: Copilot's own pull request is checked; its review comments are not.
        payload = pr_payload(f"at {BAD_IP}", login="Copilot", kind="Bot", action="opened")
        status, _ = self.run_event("pull_request", payload, FakeApi())
        self.assertEqual(status, 1)

    def test_a_private_member_is_not_mistaken_for_an_outsider(self) -> None:
        # To a viewer without the membership, a private member reads CONTRIBUTOR; the
        # permission lookup decides, and any doubt counts as inside.
        member = {"id": 9, "node_id": "IC_9", "body": f"deployed from {BAD_IP}", "user": user("pat"), "author_association": "CONTRIBUTOR", "html_url": f"{HTML}/pull/7#issuecomment-9"}
        for permission, status_wanted in (("write", 1), ("admin", 1), ("error", 1), ("read", 0)):
            api = FakeApi(comments=[dict(member)], permissions={"pat": permission})
            status, _ = self.run_event("pull_request", pr_payload(), api)
            self.assertEqual(status, status_wanted, permission)

    def test_a_hidden_comment_is_skipped(self) -> None:
        hidden = {"id": 9, "node_id": "IC_9", "body": f"from {BAD_IP}", "minimized": {"reason": "spam"}, "user": user(), "html_url": f"{HTML}/pull/7#issuecomment-9"}
        status, _ = self.run_event("pull_request", pr_payload(), FakeApi(comments=[hidden]))
        self.assertEqual(status, 0)

    def test_an_outsider_is_checked_for_credentials_only(self) -> None:
        outsider = {"id": 9, "node_id": "IC_9", "body": f"crash at {BAD_PATH} from {BAD_IP}", "user": user("reporter"), "author_association": "NONE", "html_url": f"{HTML}/pull/7#issuecomment-9"}
        status, _ = self.run_event("pull_request", pr_payload(), FakeApi(comments=[outsider]))
        self.assertEqual(status, 0)

    def test_read_only_token_still_fails_the_check(self) -> None:
        api = FakeApi(fail_writes=True)
        status, log = self.run_event("pull_request", pr_payload(f"at {BAD_IP}"), api)
        self.assertEqual(status, 1)
        self.assertIn("Could not write the hygiene comment", log)
        self.assert_no_echo(api, log)

    def test_unreadable_thread_fails_closed_even_when_the_item_is_clean(self) -> None:
        api = FakeApi(fail_reads=True)
        payload = {"action": "submitted", "pull_request": {"number": 7}, "review": {"id": 5, "body": "LGTM", "user": user(), "html_url": f"{HTML}/pull/7#pullrequestreview-5"}}
        status, log = self.run_event("pull_request_review", payload, api)
        self.assertEqual(status, 2)
        self.assertIn("could not be checked in full", log)
        self.assertEqual(api.posts + api.patches, [])

    def test_unreadable_thread_still_reports_the_item(self) -> None:
        api = FakeApi(fail_reads=True)
        status, log = self.run_event("pull_request", pr_payload(f"at {BAD_IP}"), api)
        self.assertEqual(status, 1)
        self.assertIn("only the event's own item", log)
        self.assertEqual(api.posts, [])
        self.assert_no_echo(api, log)

    def test_a_spent_time_budget_fails_closed(self) -> None:
        api = FakeApi()
        status, log = self.run_event("pull_request", pr_payload(), api, PUBLIC_HYGIENE_TIME_BUDGET="-1")
        self.assertEqual(status, 2)
        self.assertIn("time budget", log)

    def test_review_events(self) -> None:
        payload = {"action": "submitted", "pull_request": {"number": 7}, "review": {"id": 5, "body": f"see {BAD_PATH}", "user": user(), "html_url": f"{HTML}/pull/7#pullrequestreview-5"}}
        status, _ = self.run_event("pull_request_review", payload, FakeApi())
        self.assertEqual(status, 1)
        payload = {"action": "created", "pull_request": {"number": 7}, "comment": {"id": 6, "body": f"see {BAD_REF}", "user": user(), "html_url": f"{HTML}/pull/7#discussion_r6"}}
        api = FakeApi()
        status, log = self.run_event("pull_request_review_comment", payload, api)
        self.assertEqual(status, 1)
        self.assertIn("[A review comment](", api.posts[0][1]["body"])
        self.assert_no_echo(api, log)


class IssueEvents(Runner):
    def test_issue_and_comment(self) -> None:
        issue = {"id": 1, "number": 3, "title": "Bug", "body": f"from {BAD_IP}", "user": user(), "author_association": "MEMBER", "html_url": f"{HTML}/issues/3"}
        api = FakeApi(number=3, is_pr=False, issue=dict(issue))
        status, log = self.run_event("issues", {"action": "opened", "issue": issue}, api)
        self.assertEqual(status, 1)
        self.assertIn("[The issue description]", api.posts[0][1]["body"])
        self.assert_no_echo(api, log)

        clean_issue = dict(issue, body="Clean.")
        comment = {"id": 8, "node_id": "IC_8", "body": f"logs at {BAD_PATH}", "user": user(), "html_url": f"{HTML}/issues/3#issuecomment-8"}
        api = FakeApi(number=3, is_pr=False, issue=dict(clean_issue))
        status, log = self.run_event("issue_comment", {"action": "created", "issue": clean_issue, "comment": comment}, api)
        self.assertEqual(status, 1)
        self.assertIn("[A comment]", api.posts[0][1]["body"])
        self.assert_no_echo(api, log)

    def test_a_deleted_comment_clears_the_finding(self) -> None:
        issue = {"id": 1, "number": 3, "title": "Bug", "body": "Clean.", "user": user(), "html_url": f"{HTML}/issues/3"}
        gone = {"id": 8, "node_id": "IC_8", "body": f"logs at {BAD_PATH}", "user": user(), "html_url": f"{HTML}/issues/3#issuecomment-8"}
        api = FakeApi(number=3, is_pr=False, issue=dict(issue), comments=[own_comment(10, event.MARKER + "\nfindings")])
        status, _ = self.run_event("issue_comment", {"action": "deleted", "issue": issue, "comment": gone}, api)
        self.assertEqual(status, 0)
        self.assertIn("any more", api.patches[0][1]["body"])

    def test_comment_on_a_pull_request_reads_reviews_too(self) -> None:
        issue = {"id": 1, "number": 7, "title": "Fix", "body": "Clean.", "user": user(), "html_url": f"{HTML}/pull/7", "pull_request": {}}
        comment = {"id": 9, "node_id": "IC_9", "body": "ok", "user": user(), "html_url": f"{HTML}/pull/7#issuecomment-9"}
        api = FakeApi(reviews=[{"id": 2, "body": f"x {BAD_IP}", "user": user(), "html_url": f"{HTML}/pull/7#pullrequestreview-2"}])
        status, _ = self.run_event("issue_comment", {"action": "created", "issue": issue, "comment": comment}, api)
        self.assertEqual(status, 1)

    def test_our_own_comment_is_not_scanned(self) -> None:
        issue = {"id": 1, "number": 3, "title": "Bug", "body": "Clean.", "user": user(), "html_url": f"{HTML}/issues/3"}
        ours = own_comment(10, event.MARKER + " mentions `ip-address` and /home/ops/ as a rule")
        api = FakeApi(number=3, is_pr=False, issue=dict(issue), comments=[ours])
        status, log = self.run_event("issue_comment", {"action": "edited", "issue": issue, "comment": ours}, api)
        self.assertEqual(status, 0)
        self.assertIn("Checked 2 text(s)", log)

    def test_the_rendered_comment_passes_its_own_rules(self) -> None:
        kinds = ("title", "description", "comment", "commit message")
        every_rule = [
            (event.Source(kind, f"{kind}:1", f"{HTML}/issues/3#issuecomment-1", "a", "User", ()), sorted(event.rules.RULES_BY_ID))
            for kind in kinds
        ]
        self.assertEqual(event.rules.rule_ids(event.render_comment(every_rule, event.Target("pr", 3))), [])
        self.assertEqual(event.rules.rule_ids(event.render_resolved()), [])


def discussion(body: str = "Clean.", comments: list[dict[str, Any]] | None = None, more: bool = False) -> dict[str, Any]:
    return {
        "id": "D_1",
        "title": "Idea",
        "body": body,
        "url": f"{HTML}/discussions/4",
        "authorAssociation": "MEMBER",
        "author": {"login": "pat", "__typename": "User"},
        "comments": {"pageInfo": {"hasNextPage": more, "endCursor": "c1"}, "nodes": comments or []},
    }


def gql_comment(cid: str, body: str, login: str = "pat", kind: str = "User", replies: list[dict[str, Any]] | None = None, total: int | None = None) -> dict[str, Any]:
    replies = replies or []
    return {
        "id": cid,
        "body": body,
        "url": f"{HTML}/discussions/4#discussioncomment-{cid}",
        "isMinimized": False,
        "authorAssociation": "MEMBER",
        "author": {"login": login, "__typename": kind},
        "replies": {"totalCount": len(replies) if total is None else total, "nodes": replies},
    }


class DiscussionAndReleaseEvents(Runner):
    def test_discussion_reply_finding_posts_one_discussion_comment(self) -> None:
        reply = gql_comment("R_1", f"see {BAD_PATH}")
        api = FakeApi(discussion=discussion(comments=[gql_comment("C_1", "ok", replies=[reply])]))
        payload = {"action": "created", "discussion": {"number": 4, "node_id": "D_1", "title": "Idea", "body": "Clean."}, "comment": {"node_id": "C_1", "body": "ok", "user": user()}}
        status, log = self.run_event("discussion_comment", payload, api)
        self.assertEqual(status, 1)
        self.assertEqual(len(api.mutations), 1)
        self.assertIn("addDiscussionComment", api.mutations[0]["query"])
        self.assertEqual(api.mutations[0]["id"], "D_1")
        self.assert_no_echo(api, log)

    def test_discussion_comment_is_updated_and_resolved(self) -> None:
        ours = gql_comment("C_9", event.MARKER + "\nold", login="github-actions", kind="Bot")
        api = FakeApi(discussion=discussion(comments=[ours]))
        payload = {"action": "edited", "discussion": {"number": 4, "title": "Idea", "body": "Clean.", "user": user()}}
        status, _ = self.run_event("discussion", payload, api)
        self.assertEqual(status, 0)
        self.assertIn("updateDiscussionComment", api.mutations[0]["query"])
        self.assertEqual(api.mutations[0]["id"], "C_9")

    def test_too_many_replies_fails_closed(self) -> None:
        api = FakeApi(discussion=discussion(comments=[gql_comment("C_1", "ok", total=51)]))
        payload = {"action": "edited", "discussion": {"number": 4, "title": "Idea", "body": "Clean.", "user": user()}}
        status, _ = self.run_event("discussion", payload, api)
        self.assertEqual(status, 2)

    def test_release_notes_are_checked_without_a_comment(self) -> None:
        api = FakeApi()
        payload = {"action": "published", "release": {"id": 12, "name": "v1.2", "body": f"Notes ({BAD_REF})", "author": user(), "html_url": f"{HTML}/releases/tag/v1.2"}}
        status, log = self.run_event("release", payload, api)
        self.assertEqual(status, 1)
        self.assertEqual(api.posts + api.patches + api.mutations, [])
        self.assertIn("Finding in a release: private-reference", log)
        self.assert_no_echo(api, log)


class Plumbing(Runner):
    def test_a_wrong_key_says_so_too(self) -> None:
        # F12: a key the denylist was not built with fails the canary.
        with mock.patch.object(event.rules, "DENYLIST_KEY", bytes(32)):
            self.run_event("pull_request", pr_payload(), FakeApi())
        self.assertIn("internal-name rule did not run", self.summary.read_text())

    def test_a_run_without_the_key_says_so_and_checks_everything_else(self) -> None:
        with mock.patch.object(event.rules, "DENYLIST_KEY", b""):
            status, log = self.run_event("pull_request", pr_payload(f"at {BAD_IP}"), FakeApi())
        self.assertEqual(status, 1)  # the other rules still ran
        self.assertIn("internal-name rule did not run", self.summary.read_text())
        self.summary.unlink()
        key = bytes(range(32))
        with mock.patch.object(event.rules, "DENYLIST_KEY", key), mock.patch.object(event.rules, "CANARY", event.rules.term_hash(event.rules.CANARY_TERM, key)):
            self.run_event("pull_request", pr_payload(), FakeApi())
        self.assertNotIn("did not run", self.summary.read_text())

    KEY = bytes(range(32))

    def keyed(self, on: bool) -> Any:
        """Run with a valid denylist key, or with none."""
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(event.rules, "DENYLIST_KEY", self.KEY if on else b""))
        stack.enter_context(mock.patch.object(event.rules, "CANARY", event.rules.term_hash(event.rules.CANARY_TERM, self.KEY)))
        return stack

    def earlier_comment(self, *found: tuple[str, str, list[str]]) -> str:
        """The comment an earlier run left: (kind, url, rule ids) for each item."""
        return event.render_comment(
            [(event.Source(kind, kind, url, "author", "User", ()), ids) for kind, url, ids in found], event.Target("pr", 7)
        )

    def test_a_run_without_the_key_keeps_an_earlier_internal_name_finding(self) -> None:
        name_row = ("description", f"{HTML}/pull/7", ["internal-name"])
        for found in ([name_row], [("comment", f"{HTML}/pull/7#issuecomment-9", ["ip-address"]), name_row]):
            api = FakeApi(comments=[own_comment(55, self.earlier_comment(*found))])
            with self.keyed(False):
                status, log = self.run_event("pull_request", pr_payload(), api)
            self.assertEqual(status, 0)
            written = api.patches[0][1]["body"] if api.patches else api.comments[0]["body"]
            self.assertNotIn("any more", written)
            self.assertIn(f"| [The pull request description]({HTML}/pull/7) | `internal-name` |", written)
            self.assertNotIn("`ip-address`", written)  # that rule did run, and the text is fixed
            self.assertIn("earlier run", written)
            self.assertIn("internal-name", log)
            # The next such run has nothing to change.
            api = FakeApi(comments=[own_comment(55, written)])
            with self.keyed(False):
                self.run_event("pull_request", pr_payload(), api)
            self.assertEqual(api.posts + api.patches, [])
            # A run with the key settles it.
            api = FakeApi(comments=[own_comment(55, written)])
            with self.keyed(True):
                self.run_event("pull_request", pr_payload(), api)
            self.assertIn("any more", api.patches[0][1]["body"])

    def test_a_finding_is_kept_after_the_comment_was_edited_in_a_browser(self) -> None:
        # A browser's text area sends CRLF line ends.
        earlier = self.earlier_comment(("description", f"{HTML}/pull/7", ["internal-name"])).replace("\n", "\r\n")
        api = FakeApi(comments=[own_comment(55, earlier)])
        with self.keyed(False):
            self.run_event("pull_request", pr_payload(), api)
        body = api.patches[0][1]["body"]
        self.assertIn(f"| [The pull request description]({HTML}/pull/7) | `internal-name` |", body)
        self.assertNotIn("\r", body)

    def test_a_run_without_the_key_adds_its_findings_to_the_kept_one(self) -> None:
        earlier = self.earlier_comment(("commit message", f"{HTML}/commit/a1", ["internal-name"]), ("title", f"{HTML}/pull/7", ["internal-name"]))
        api = FakeApi(comments=[own_comment(55, earlier)])
        with self.keyed(False):
            status, log = self.run_event("pull_request", pr_payload(f"at {BAD_IP}"), api)
        self.assertEqual(status, 1)
        body = api.patches[0][1]["body"]
        self.assertEqual(body.count("`internal-name`"), 2 + 1)  # both rows, and the note on them
        self.assertIn(f"| [The pull request description]({HTML}/pull/7) | `ip-address` |", body)
        self.assertIn("force-push the branch", body)
        self.assertIn("only GitHub Support can remove", body)
        self.assertEqual(event.rules.rule_ids(body), [])
        self.assert_no_echo(api, log)

    def test_a_kept_finding_survives_in_a_discussion_too(self) -> None:
        ours = gql_comment("C_9", self.earlier_comment(("comment", f"{HTML}/discussions/4#discussioncomment-1", ["internal-name"])), login="github-actions", kind="Bot")
        api = FakeApi(discussion=discussion(comments=[ours]))
        payload = {"action": "edited", "discussion": {"number": 4, "title": "Idea", "body": "Clean.", "user": user()}}
        with self.keyed(False):
            status, _ = self.run_event("discussion", payload, api)
        self.assertEqual(status, 0)
        self.assertNotIn("any more", "".join(m["body"] for m in api.mutations))

    def test_without_the_key_other_comments_are_resolved_as_before(self) -> None:
        for body in (self.earlier_comment(("description", f"{HTML}/pull/7", ["ip-address"])), event.render_resolved()):
            api = FakeApi(comments=[own_comment(55, body)])
            with self.keyed(False):
                self.run_event("pull_request", pr_payload(), api)
            after = api.patches[0][1]["body"] if api.patches else body
            self.assertEqual(after, event.render_resolved())
        # A comment by someone else that looks like ours is not read.
        impostor = {"id": 56, "body": self.earlier_comment(("description", f"{HTML}/pull/7", ["internal-name"])), "user": user("mallory"), "author_association": "NONE", "html_url": f"{HTML}/pull/7#issuecomment-56"}
        api = FakeApi(comments=[impostor])
        with self.keyed(False):
            self.run_event("pull_request", pr_payload(), api)
        self.assertEqual(api.posts + api.patches, [])

    def test_unrelated_event_is_a_no_op(self) -> None:
        status, log = self.run_event("push", {"ref": "refs/heads/main"}, FakeApi())
        self.assertEqual(status, 0)
        self.assertIn("Nothing to check", log)

    def test_missing_environment(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(event.run({}, FakeApi()), 2)
            self.assertEqual(event.run({"GITHUB_EVENT_PATH": "/nonexistent/x.json", "GITHUB_REPOSITORY": REPO}, FakeApi()), 2)
            self.assertEqual(event.run({"GITHUB_EVENT_PATH": "x", "GITHUB_REPOSITORY": "bad repo"}, FakeApi()), 2)

    def test_link_only_for_github_urls(self) -> None:
        source = event.Source("comment", "comment:1", "javascript:alert(1)", "a", "User", ())
        self.assertEqual(event._link(source, event.Target("pr", 1)), "A comment")

    def test_rest_api_refuses_plain_http(self) -> None:
        with self.assertRaises(event.ApiError):
            event.RestApi("http://api.example.org", "t")

    def test_main_hides_unexpected_errors(self) -> None:
        with mock.patch.object(event, "run", side_effect=ValueError("secret text " + BAD_IP)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(event.main(), 2)
        self.assertIn("ValueError", out.getvalue())
        self.assertNotIn(BAD_IP, out.getvalue())

    def test_main_reports_api_errors(self) -> None:
        with mock.patch.object(event, "run", side_effect=event.ApiError("GET /x: HTTP 502", 502)):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(event.main(), 2)
        self.assertIn("HTTP 502", out.getvalue())


CALLER = Path(__file__).resolve().parents[1] / "workflows" / "public-text.yml"


def group_of(event_name: str, payload: dict[str, Any], repo: str = REPO) -> str:
    """The caller's concurrency group for an event: the expression in the workflow file,
    with GitHub's operators read as Python's (`&&` and `||` answer an operand in both)."""
    line = re.search(r"^  group: (.+)$", CALLER.read_text(encoding="utf-8"), re.MULTILINE)
    assert line is not None
    github = {"event": payload, "event_name": event_name, "repository": repo}

    def get(path: str) -> Any:
        value: Any = github
        for part in path.split(".")[1:]:
            value = value.get(part) if isinstance(value, dict) else None
        return value

    def fill(m: re.Match[str]) -> str:
        code = re.sub(r"\bgithub(?:\.\w+)+", lambda ref: f"get({ref.group(0)!r})", m.group(1))
        code = code.replace("&&", " and ").replace("||", " or ")
        known = {"get": get, "format": lambda text, *args: text.format(*args), "startsWith": lambda a, b: str(a or "").startswith(b)}
        value = eval(code, {"__builtins__": {}}, known)  # noqa: S307 - this repository's own workflow file
        return "" if value is None or value is False else str(value)

    return re.sub(r"\$\{\{(.+?)\}\}", fill, line.group(1).strip())


@unittest.skipUnless(CALLER.exists(), "a caller's run checks out this directory only")
class CallerGroup(unittest.TestCase):
    """Which runs of the caller queue behind each other."""

    def pr(self, head: str | None) -> dict[str, Any]:
        return {"pull_request": {"number": 7, "head": {"repo": {"full_name": head} if head else None}}}

    def test_one_group_for_a_thread(self) -> None:
        own = [group_of(name, self.pr(REPO)) for name in ("pull_request", "pull_request_review", "pull_request_review_comment")]
        own.append(group_of("issue_comment", {"issue": {"number": 7}}))
        self.assertEqual(set(own), {"public-hygiene-7"})
        self.assertEqual(group_of("discussion", {"discussion": {"number": 4}}), "public-hygiene-4")
        self.assertEqual(group_of("release", {"release": {"id": 12}}), "public-hygiene-release-12")

    def test_a_forks_pull_request_runs_have_their_own_group(self) -> None:
        for head in ("someone/app", None):  # None: the fork is gone
            for name in ("pull_request", "pull_request_review", "pull_request_review_comment"):
                self.assertEqual(group_of(name, self.pr(head)), "public-hygiene-7-fork", (name, head))

    def test_pull_request_target_stays_in_the_threads_group(self) -> None:
        # It runs in the base repository with the key and a token that can write, also for a fork.
        for head in (REPO, "someone/app", None):
            self.assertEqual(group_of("pull_request_target", self.pr(head)), "public-hygiene-7", head)


if __name__ == "__main__":
    unittest.main()
