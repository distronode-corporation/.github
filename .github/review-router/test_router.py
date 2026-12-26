"""Unit tests of the review router. Run: python3 -I -B -m unittest discover -s <this directory>.

`fixtures/pulls.json` holds real pull requests of this organization, as GitHub answered the
router's own query: trimmed, and without the names of outside contributors. The scenarios
are built from the same real check runs and comments, so a test changes the times and the
order of things, never what a bot says. The exception is Codex refusing a request, which
has not been seen yet.
"""

from __future__ import annotations

import contextlib
import copy
import inspect
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bots
import decide as decide_module
import ignored
import merges
import router
import snapshot
from bots import BOTS
from decide import OVERRIDE, Facts, decide
from github import ApiError
from snapshot import CODERABBIT, CODEX, CUBIC, Check, Comment, Commit, PullRequest, Review, Run

with open(os.path.join(HERE, "fixtures", "pulls.json"), encoding="utf-8") as _f:
    PULLS = json.load(_f)

with open(os.path.join(HERE, "fixtures", "releases.json"), encoding="utf-8") as _f:
    RELEASES = json.load(_f)

ME = "distronode-com"
OWNER = "code-owner"
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
HEAD, OLD, OLDER, MAIN = "a" * 40, "b" * 40, "c" * 40, "d" * 40
CODERABBIT_LISTS = """
reviews:
  auto_review:
    enabled: true
    base_branches:
      - "^release/.*$"
  path_filters:
    # comment
    - "!**/*.lock"
    - "!**/generated/**"
  path_instructions:
    - path: "**/*.py"
"""
CUBIC_LISTS = """
reviews:
  ignore:
    max_changed_lines: 3000
    files:
      - "**/Cargo.lock"
      - "**/generated/**"
      - "**/tests/**"
"""


BEFORE_MERGE, MERGED = "2026-12-20T09:00:00Z", "2026-12-20T10:00:00Z"


def passed_before_the_merge(p: dict[str, Any]) -> None:
    """Makes a merged pull request of a release one that the router let through."""
    p.update(mergedAt=MERGED, baseRefName="main")
    p["commits"]["nodes"][0]["commit"]["status"] = {"context": {
        "state": "SUCCESS", "createdAt": BEFORE_MERGE, "creator": {"login": ME}, "targetUrl": f"https://example.test/run#{p['number']}@main"}}


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


def fixture(name: str, now: datetime = NOW) -> PullRequest:
    return snapshot.parse_pr(name.rsplit("-", 1)[0], "district" if "scheduler" in name else "main", copy.deepcopy(PULLS[name]), now)


def real_run(name: str, app: str, title: str) -> dict[str, Any]:
    key = "coderabbit" if app == CODERABBIT else "cubic"
    for c in PULLS[name]["commits"]["nodes"]:
        for s in c["commit"][key]["nodes"]:
            for r in s["checkRuns"]["nodes"]:
                if r["title"] == title:
                    return r
    raise AssertionError(f"no {title} in {name}")


def real_comment(name: str, login: str, text: str) -> str:
    return next(c["body"] for c in PULLS[name]["comments"]["nodes"] if c["author"]["login"] == login and text in c["body"])


CR_DONE = real_run("district-android-253", CODERABBIT, "Finished")
CR_CARRIED = next(r for c in PULLS["bridgewatch-224"]["commits"]["nodes"] for r in c["commit"]["coderabbit"]["nodes"][0]["checkRuns"]["nodes"]
                  if "carried forward" in r["summary"])
CR_LIMITED = real_run("bridgewatch-224", CODERABBIT, "Review rate limited")
CR_SKIPPED = real_run("bridgewatch-224", CODERABBIT, "Review skipped: reviews are disabled for this base branch")
CR_MANUAL = real_run("mcp-frontdesk-49", CODERABBIT, "Review skipped: manual review required for this OSS repository")
CUBIC_DONE = real_run("worldinmotion-278", CUBIC, "AI review completed")
CUBIC_LIMITED = real_run("bridgewatch-224", CUBIC, "AI review line limit reached")
CUBIC_MERGE = real_run("bridgewatch-224", CUBIC, "AI review not needed for merge commit")
CR_LIMIT_NOTE = real_comment("bridgewatch-224", CODERABBIT, "rate limited by")
CR_CHAT_LIMIT = real_comment("district-linux-170", CODERABBIT, "Rate Limit Exceeded")
CUBIC_STARTED = real_comment("worldinmotion-278", CUBIC, "I have started")
CUBIC_WONT = real_comment("district-android-224", CUBIC, "Couldn't start")
CODEX_STATE = real_comment("worldinmotion-390", CODEX, "codex-review-state")
CR_IN_PROGRESS = "<!-- This is an auto-generated comment: summarize by coderabbit.ai -->\n<!-- This is an auto-generated comment: review in progress by coderabbit.ai -->"


class Scenario:
    """One pull request, number 7 of `repo`, that a test adds events to."""

    def __init__(self, repo: str = "repo", number: int = 7, pushed: float = 60, **over: Any) -> None:
        self.ids = number * 1000
        values: dict[str, Any] = dict(
            repo=repo, number=number, head=HEAD, base="main", head_ref="fix/x", default_branch="main", draft=False, cross=False,
            in_queue=False, author=ME, author_bot=False, association="MEMBER", lines=20, pushed=ago(pushed), ready=ago(pushed),
            files=[("src/a.py", 20)], commits=[Commit(OLDER, [MAIN], ME), Commit(OLD, [OLDER], ME), Commit(HEAD, [OLD], ME)],
            runs={CODERABBIT: [], CUBIC: []}, checks=[Check("test", 1, "ok", ago(pushed))])
        self.pr = PullRequest(**{**values, **over})
        self.free: dict[str, Any] = {}
        self.facts: dict[str, Any] = {}

    def run(self, app: str, raw: dict[str, Any], start: float, end: float | None = None, commit: str = HEAD) -> "Scenario":
        text = {k: re.sub(r"/pull/\d+", f"/pull/{self.pr.number}", raw[k] or "") for k in ("summary", "detailsUrl")}
        done = end is not None
        self.pr.runs[app].append(Run(commit, "COMPLETED" if done else "IN_PROGRESS", raw["conclusion"] if done else "",
                                     raw["title"] if done else "", text["summary"] if done else "", text["detailsUrl"], ago(start),
                                     ago(end) if end is not None else None))
        return self

    def says(self, author: str, body: str, at: float, edited: float | None = None, bot: bool | None = None,
             association: str = "MEMBER", editor: str = "") -> "Scenario":
        self.ids += 1
        is_bot = author in (CODERABBIT, CUBIC, CODEX) if bot is None else bot
        self.pr.comments.append(Comment(self.ids, author, is_bot, "NONE" if is_bot else association, ago(at),
                                        ago(edited) if edited is not None else None, editor, body))
        self.pr.comments.sort(key=lambda c: c.created)
        return self

    def asks(self, key: str, at: float, **kw: Any) -> "Scenario":
        return self.says(ME, BOTS[key].full, at, **kw)

    def limited(self, at: float, minutes: int = 36) -> "Scenario":
        return self.says(CODERABBIT, CR_LIMIT_NOTE.replace("36 minutes", f"{minutes} minutes"), 500, edited=at)

    def codex(self, commit: str, at: float, status: str = "completed") -> "Scenario":
        body = re.sub(r'"code_review":\{"commit_sha":"\w+"', f'"code_review":{{"commit_sha":"{commit}"', CODEX_STATE)
        return self.says(CODEX, body.replace('"status":"completed"', f'"status":"{status}"', 1), at, editor=CODEX)

    def views(self) -> dict[str, bots.View]:
        return {k: bots.read(b, self.pr, ME, NOW) for k, b in BOTS.items()}

    def decide(self) -> decide_module.Decision:
        free = dict(self.free)
        if until := bots.coderabbit_free_at([self.pr], NOW).get((self.pr.repo, self.pr.author)):
            free.setdefault("coderabbit", (until, "is out of reviews"))
        if until := bots.cubic_free_at([self.pr], [], NOW):
            free.setdefault("cubic", (until, "is out of lines this month"))
        values: dict[str, Any] = dict(
            now=NOW, order=list(BOTS), quiet=timedelta(minutes=5), required=[("test", 1)], owners=[OWNER],
            coderabbit_ignores=ignored.coderabbit_rules(CODERABBIT_LISTS, ""), cubic_ignores=ignored.cubic_rules(CUBIC_LISTS), free_at=free)
        return decide(self.pr, self.views(), Facts(**{**values, **self.facts}))


class Case(unittest.TestCase):
    def check(self, s: Scenario, state: str, why: str, ask: str | None = None) -> decide_module.Decision:
        d = s.decide()
        self.assertEqual((d.state, d.ask.body if d.ask else None), (state, ask), d.why)
        self.assertIn(why, d.why)
        self.assertLessEqual(len(d.why), 140)
        return d


class RealPullRequests(Case):
    """What the parser and the readers make of pull requests exactly as GitHub has them."""

    def read(self, name: str) -> tuple[PullRequest, dict[str, bots.View]]:
        pr = fixture(name)
        return pr, {k: bots.read(b, pr, ME, NOW) for k, b in BOTS.items()}

    def test_coderabbit_read_the_head_after_a_request(self) -> None:
        pr, v = self.read("district-android-253")
        self.assertIn(pr.head, v["coderabbit"].read)
        self.assertFalse(v["coderabbit"].waiting)
        self.assertNotIn(pr.head, v["cubic"].read)
        self.assertEqual(v["cubic"].answer.until, datetime(2027, 1, 7, tzinfo=timezone.utc))

    def test_the_green_check_of_a_carried_forward_review_is_no_review(self) -> None:
        pr, v = self.read("bridgewatch-224")
        self.assertEqual((CR_CARRIED["conclusion"], CR_CARRIED["title"]), ("SUCCESS", "Finished"))
        carried = next(r.commit for r in pr.runs[CODERABBIT] if "carried forward" in r.summary)
        self.assertNotIn(carried, v["coderabbit"].read)
        self.assertNotIn(pr.head, v["coderabbit"].read)
        self.assertEqual(v["coderabbit"].answer.why, "is out of reviews")

    def test_an_outside_contributors_pull_request(self) -> None:
        for name in ("mcp-frontdesk-49", "homebrew-tap-70"):
            self.assertFalse(fixture(name).trusted, name)
        pr, v = self.read("mcp-frontdesk-49")
        self.assertIn(pr.head, v["coderabbit"].read)

    def test_a_merge_from_main_after_the_review(self) -> None:
        pr, v = self.read("district-core-swift-143")
        self.assertNotIn(pr.head, v["coderabbit"].read)
        facts = Facts(NOW, list(BOTS), timedelta(0), [], [], ignored.Rules([]), ignored.Rules([]),
                      in_base=lambda sha: True, merge_changes=lambda sha: [])
        self.assertEqual(decide(pr, v, facts).state, "success")

    def test_codex_keeps_the_last_commit_it_read(self) -> None:
        pr, v = self.read("worldinmotion-390")
        self.assertEqual(list(v["codex"].read), ["1ab5ac08daea745809515b7396918ad92e9d8c03"])
        self.assertTrue(v["codex"].known)

    def test_cubic_answers_a_request_by_hand(self) -> None:
        pr, v = self.read("worldinmotion-278")
        self.assertEqual(len(v["cubic"].asked), 3)
        self.assertFalse(v["cubic"].waiting)
        self.assertTrue(v["cubic"].read)

    def test_the_chat_limit_names_a_time(self) -> None:
        pr, _ = self.read("district-linux-170")
        at = datetime(2026, 12, 20, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(bots.coderabbit_messages_free_at([pr], ME, at), datetime(2026, 12, 20, 2, 12, 9, tzinfo=timezone.utc))
        self.assertIsNone(bots.coderabbit_messages_free_at([pr], ME, NOW))


class Reviewed(Case):
    def test_each_bot(self) -> None:
        self.check(Scenario().run(CODERABBIT, CR_DONE, 20, 10), "success", "CodeRabbit read this commit")
        self.check(Scenario().run(CUBIC, CUBIC_DONE, 20, 10), "success", "cubic read this commit")
        self.check(Scenario().codex(HEAD, 10), "success", "Codex read this commit")

    def test_a_review_counts_while_ci_is_red_and_another_bot_is_at_work(self) -> None:
        s = Scenario(checks=[Check("test", 1, "failed", ago(9))]).run(CODERABBIT, CR_DONE, 20, 10).run(CUBIC, CUBIC_DONE, 5)
        self.check(s, "success", "CodeRabbit")

    def test_green_checks_that_are_no_review(self) -> None:
        for app, raw in ((CODERABBIT, CR_CARRIED), (CODERABBIT, CR_SKIPPED), (CODERABBIT, CR_LIMITED), (CUBIC, CUBIC_MERGE), (CUBIC, CUBIC_LIMITED)):
            self.assertEqual(Scenario().run(app, raw, 20, 10).decide().state, "pending", raw["title"])
        queue = {**CR_DONE, "title": "Pull request review passed", "summary": ""}
        self.assertEqual(Scenario().run(CODERABBIT, queue, 20, 20).decide().state, "pending")

    def test_coderabbit_must_say_the_review_was_completed(self) -> None:
        # Everything else as in a real review: the step that ran, the link, the green tick.
        other = {**CR_DONE, "summary": CR_DONE["summary"].replace("Review completed", "Prior review carried forward")}
        self.assertNotEqual(other["summary"], CR_DONE["summary"])
        self.assertIn("Generate review feedback | Completed", other["summary"])
        self.assertEqual(Scenario().run(CODERABBIT, other, 20, 10).decide().state, "pending")

    def test_a_review_of_the_same_commit_on_another_pull_request(self) -> None:
        for app, raw in ((CODERABBIT, CR_DONE), (CUBIC, CUBIC_DONE)):
            s = Scenario().run(app, raw, 20, 10)
            s.pr.runs[app][0].summary = s.pr.runs[app][0].summary.replace("/pull/7", "/pull/70")
            s.pr.runs[app][0].url = s.pr.runs[app][0].url.replace("/pull/7", "/pull/70")
            self.assertEqual(s.decide().state, "pending")

    def test_only_the_bots_own_words_count(self) -> None:
        state = CODEX_STATE.replace("1ab5ac08daea745809515b7396918ad92e9d8c03", HEAD)
        self.assertEqual(Scenario().says(ME, state, 10).decide().state, "pending")  # a person's comment
        self.assertEqual(Scenario().says(CODEX, state, 10, bot=False).decide().state, "pending")  # a user of that name
        self.assertEqual(Scenario().says(CODEX, state, 10, edited=5, editor=ME).decide().state, "pending")  # edited since
        self.assertEqual(Scenario().says(CODEX, state, 10, edited=5, editor=CODEX).decide().state, "success")
        self.assertEqual(Scenario().says(CODEX, "The description says:\n" + state, 10).decide().state, "pending")  # a quotation
        quoted = {**CR_DONE, "summary": "Result: Skipped - " + CR_DONE["summary"]}
        self.assertEqual(Scenario().run(CODERABBIT, quoted, 20, 10).decide().state, "pending")
        self.assertEqual(bots.coderabbit_free_at([Scenario().run(CODERABBIT, quoted, 20, 10).pr], NOW), {})
        self.assertEqual(Scenario().says(CODEX, "<!-- codex-review-state:v1 {\"code_review\":[]} -->", 10).decide().state, "pending")

    def test_a_new_base_branch_by_hand_needs_a_new_review(self) -> None:
        node = copy.deepcopy(PULLS["district-android-253"])
        node["timelineItems"]["nodes"].append({"__typename": "BaseRefChangedEvent", "createdAt": "2026-12-26T01:00:00Z"})
        pr = snapshot.parse_pr("district-android", "main", node, NOW)
        self.assertEqual(bots.read(BOTS["coderabbit"], pr, ME, NOW).read, {})


class Merges(Case):
    def merged(self, **facts: Any) -> Scenario:
        s = Scenario(commits=[Commit(OLDER, [MAIN], ME), Commit(OLD, [OLDER], ME), Commit(HEAD, [OLD, MAIN], ME)])
        s.facts = {"in_base": lambda sha: sha == MAIN, "merge_changes": lambda sha: [], **facts}
        return s.run(CODERABBIT, CR_DONE, 90, 80, OLD)

    def test_only_merges_from_the_base_since(self) -> None:
        self.check(self.merged(), "success", f"CodeRabbit read this change at {OLD[:7]}; only merges from main since")

    def test_a_merge_that_changed_something(self) -> None:
        for changed in (["src/a.py"], ["CHANGELOG.md", "src/a.py"], ["docs/CHANGELOG.md"], ["tests/a.py"], None):  # None: could not be told
            self.check(self.merged(merge_changes=lambda sha: changed), "pending", "Asked CodeRabbit", "@coderabbitai review")

    def test_a_merge_that_changed_only_what_no_bot_reads(self) -> None:
        for changed in (["CHANGELOG.md"], ["Cargo.lock"], ["a/generated/b.c", "CHANGELOG.md"]):
            self.assertEqual(self.merged(merge_changes=lambda sha: changed).decide().state, "success", changed)

    def test_every_merge_since_the_review_is_looked_at(self) -> None:
        s = self.merged()
        s.pr.commits = [Commit(OLDER, [MAIN], ME), Commit(OLD, [OLDER, MAIN], ME), Commit(HEAD, [OLD, MAIN], ME)]
        s.pr.runs[CODERABBIT][0].commit = OLDER
        self.assertEqual(s.decide().state, "success")
        for bad in (HEAD, OLD):
            s.facts["merge_changes"] = lambda sha: ["src/a.py"] if sha == bad else []
            self.assertEqual(s.decide().state, "pending")
        many = [Commit(str(i) * 40, [str(i - 1) * 40, MAIN], ME) for i in range(1, 8)]
        for merged, state in ((5, "success"), (6, "pending")):
            s = Scenario(head=str(merged) * 40, commits=[Commit("0" * 40, [MAIN], ME), *many[:merged]])
            s.facts = {"in_base": lambda sha: sha == MAIN, "merge_changes": lambda sha: []}
            self.assertEqual(s.run(CODERABBIT, CR_DONE, 90, 80, "0" * 40).decide().state, state, merged)

    def test_a_merge_of_three(self) -> None:
        s = self.merged(in_base=lambda sha: sha in (MAIN, "9" * 40))
        s.pr.commits[-1].parents = [OLD, MAIN, "9" * 40]
        self.assertEqual(s.decide().state, "pending")

    def test_cubic_leaves_a_merge_to_the_next_bot(self) -> None:
        s = self.merged(merge_changes=lambda sha: ["src/a.py"], order=["cubic", "codex"])
        s.pr.runs[CODERABBIT].clear()
        s.run(CUBIC, CUBIC_DONE, 90, 80, OLD).run(CUBIC, CUBIC_MERGE, 50, 50)
        self.assertEqual(s.views()["cubic"].answer.why, "does not read merge commits")
        self.assertNotIn(HEAD, s.views()["cubic"].read)
        self.check(s, "pending", "Asked Codex", "@codex review")

    def test_a_merge_of_another_branch(self) -> None:
        self.assertEqual(self.merged(in_base=lambda sha: False).decide().state, "pending")

    def test_a_commit_after_the_review(self) -> None:
        self.check(Scenario().run(CODERABBIT, CR_DONE, 90, 80, OLD), "pending", "Asked CodeRabbit", "@coderabbitai review")

    def test_a_commit_that_changes_nothing_is_still_a_commit(self) -> None:
        s = Scenario().run(CODERABBIT, CR_DONE, 90, 80, OLD)
        s.facts = {"in_base": lambda sha: True, "merge_changes": lambda sha: []}
        self.assertEqual(s.decide().state, "pending")

    def test_a_force_push_leaves_the_old_review_behind(self) -> None:
        s = Scenario(commits=[Commit(HEAD, [MAIN], ME)]).run(CODERABBIT, CR_DONE, 90, 80, OLD)
        self.check(s, "pending", "Asked CodeRabbit", "@coderabbitai review")


class RealGit(unittest.TestCase):
    """Merges in a small repository of its own, looked at with the git that is installed."""

    def setUp(self) -> None:
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.home, self.work = holder.name, os.path.join(holder.name, "work")
        self.git("init", "-q", "-b", "main", self.work, cwd=self.home)
        self.commit("start", "f.txt", "".join(f"line {i}\n" for i in range(12)))
        self.git("branch", "topic")
        self.commit("base", "f.txt", "base\n" + self.read("f.txt"))
        self.main = self.git("rev-parse", "main")
        self.git("checkout", "-q", "topic")
        self.commit("topic", "f.txt", self.read("f.txt") + "topic\n")
        self.looks = merges.Merges(self.home)
        self.addCleanup(self.looks.close)

    def git(self, *args: str, cwd: str = "") -> str:
        env = {"PATH": os.environ["PATH"], "HOME": self.home, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com",
               "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}
        return subprocess.run(["git", *args], cwd=cwd or self.work, env=env, check=True, capture_output=True, text=True).stdout.strip()

    def read(self, name: str) -> str:
        with open(os.path.join(self.work, name), encoding="utf-8") as f:
            return f.read()

    def write(self, name: str, text: str) -> None:
        with open(os.path.join(self.work, name), "w", encoding="utf-8") as f:
            f.write(text)

    def commit(self, message: str, name: str, text: str) -> str:
        self.write(name, text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def merge(self, **files: str) -> str:
        """main merged into the branch, with `files` as its author left them."""
        try:
            self.git("merge", "-q", "--no-commit", "--no-ff", self.main)
        except subprocess.CalledProcessError:
            pass  # conflicts
        for name, text in files.items():
            self.write(name.replace("_", "."), text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "merge")
        return self.git("rev-parse", "HEAD")

    def changed(self, commit: str) -> list[str]:
        self.git("clone", "-q", "--bare", self.work, os.path.join(self.home, "app.git"), cwd=self.home)
        self.git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=os.path.join(self.home, "app.git"))
        return self.looks.changed("app", commit)

    def test_the_merge_git_makes(self) -> None:
        self.assertEqual(self.changed(self.merge()), [])

    def test_the_same_lines_in_another_place(self) -> None:
        lines = ["base", *(f"line {i}" for i in range(12))]
        self.assertEqual(self.changed(self.merge(f_txt="\n".join(lines[:5] + ["topic"] + lines[5:]) + "\n")), ["f.txt"])

    def test_something_more(self) -> None:
        self.assertEqual(self.changed(self.merge(new_txt="x\n")), ["new.txt"])

    def test_a_conflict_is_a_file_that_somebody_wrote(self) -> None:
        self.git("checkout", "-q", "main")
        self.main = self.commit("base again", "f.txt", self.read("f.txt") + "base end\n")
        self.git("checkout", "-q", "topic")
        self.assertEqual(self.changed(self.merge(f_txt="".join(["base\n", *(f"line {i}\n" for i in range(12)), "topic\n", "base end\n"]))), ["f.txt"])

    def test_a_conflict_counts_whatever_the_trees_say(self) -> None:
        """git leaves one side of these in the tree it makes, which can be what the person chose."""
        for name in ("old.py", "pic.bin"):
            self.git("checkout", "-q", "main")
            self.write(name, "\0start\n")
            self.main = self.commit("file", "unrelated.txt", name)
            self.git("checkout", "-q", "topic")
            self.git("merge", "-q", self.main)
            self.commit("theirs", name, "\0topic\n")
        self.git("checkout", "-q", "main")
        self.git("rm", "-q", "old.py")
        self.main = self.commit("gone, and another picture", "pic.bin", "\0base\n")
        self.git("checkout", "-q", "topic")
        self.git("checkout", "-q", "-b", "second")
        # The same next to a file that the trees do say something about.
        second = self.merge(old_py="\0topic\n", pic_bin="\0topic\n", more_py="x\n")
        self.git("checkout", "-q", "topic")
        merged = self.merge(old_py="\0topic\n", pic_bin="\0topic\n")
        parents = self.git("show", "-s", "--format=%P", merged).split()
        made = subprocess.run(["git", "merge-tree", "--write-tree", "--no-messages", "--name-only", *parents], cwd=self.work, capture_output=True, text=True)
        self.assertEqual((made.returncode, made.stdout.split()[0]), (1, self.git("rev-parse", f"{merged}^{{tree}}")))
        self.assertEqual(self.changed(merged), ["old.py", "pic.bin"])
        self.assertEqual(self.looks.changed("app", second), ["more.py", "old.py", "pic.bin"])

    def test_a_conflict_without_a_name_is_no_clear_answer(self) -> None:
        merged, real = self.merge(), self.looks._git
        for status, more in ((1, ""), (0, "a.py\0")):
            def git(*args: str, ok: tuple[int, ...] = (0,)) -> str:
                out = real(*args, ok=ok)
                if "merge-tree" in args:
                    self.looks.status = status
                    return out + more
                return out

            with mock.patch.object(self.looks, "_git", git), self.assertRaisesRegex(merges.Unknown, "no clear answer"):
                self.changed(merged) if status else self.looks.changed("app", merged)

    def test_what_is_known_needs_no_git(self) -> None:
        looks = merges.Merges("", {("app", HEAD): ["a.py"]}, seconds=0)
        self.assertEqual(looks.changed("app", HEAD), ["a.py"])
        with self.assertRaisesRegex(merges.Unknown, "no time left"):
            looks.changed("app", OLD)
        self.assertIsNone(looks.folder)

    def test_no_attribute_file_has_a_say(self) -> None:
        self.git("checkout", "-q", "main")
        self.main = self.commit("ours", ".gitattributes", "* merge=binary\n")
        self.git("checkout", "-q", "topic")
        merged = self.merge(f_txt="base\n" + self.read("f.txt"))
        self.assertEqual(self.changed(merged), [])

    def test_an_odd_name(self) -> None:
        self.assertEqual(self.changed(self.merge(**{'b\n"\u00e9': "x"})), ['b\n"\u00e9'])

    def test_what_is_no_clear_answer(self) -> None:
        plain = self.git("rev-parse", "HEAD")
        for commit, why in ((plain, "1 parents"), ("e" * 40, "exit status"), ("main", "not a commit"), ("--all", "not a commit")):
            with self.assertRaisesRegex(merges.Unknown, why):
                self.changed(commit) if commit == plain else self.looks.changed("app", commit)
        with self.assertRaisesRegex(merges.Unknown, "exit status"):
            self.looks.changed("gone", plain)
        with mock.patch.object(merges, "CALL_SECONDS", 0.0001), self.assertRaisesRegex(merges.Unknown, "TimeoutExpired"):
            self.looks.changed("app", "e" * 40)
        self.looks.spent = merges.ALL_SECONDS
        with self.assertRaisesRegex(merges.Unknown, "no time left"):
            self.looks.changed("app", plain)

    def test_git_gets_no_token_and_no_configuration(self) -> None:
        self.looks.folder = tempfile.TemporaryDirectory()
        with mock.patch.dict(os.environ, {"GH_TOKEN": "secret", "GIT_DIR": "/x"}), mock.patch.object(merges.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
            self.looks._git("version")
        self.assertIn(f"--attr-source={merges.EMPTY_TREE}", run.call_args.args[0])
        env = run.call_args.kwargs["env"]
        self.assertEqual((env["GIT_CONFIG_NOSYSTEM"], env["GIT_CONFIG_GLOBAL"], env["GIT_TERMINAL_PROMPT"], env["HOME"]), ("1", os.devnull, "0", self.looks.folder.name))
        self.assertFalse({"GH_TOKEN", "GIT_DIR"} & set(env))
        self.assertLessEqual(run.call_args.kwargs["timeout"], merges.CALL_SECONDS)


class Waiting(Case):
    def test_ci(self) -> None:
        self.check(Scenario(checks=[]), "pending", "Waits for CI: test not finished")
        self.check(Scenario(checks=[Check("test", 1, "running", ago(5))]), "pending", "Waits for CI: test not finished")
        self.check(Scenario(checks=[Check("test", 1, "failed", ago(5))]), "pending", "Waits for CI: test did not pass")
        self.check(Scenario(checks=[Check("test", 2, "ok", ago(5))]), "pending", "Waits for CI")  # another app's
        rerun = [Check("test", 1, "ok", ago(5)), Check("test", 1, "failed", ago(50))]
        self.assertIsNotNone(Scenario(checks=rerun).decide().ask)

    def test_a_commit_status_does_not_say_which_app_set_it(self) -> None:
        self.assertIsNotNone(Scenario(checks=[Check("test", None, "ok", ago(5))]).decide().ask)
        self.check(Scenario(checks=[Check("test", None, "failed", ago(5))]), "pending", "Waits for CI: test did not pass")

    def test_a_check_run_of_the_app_goes_before_a_commit_status(self) -> None:
        def both(app: str, status: str, needs: int | None = 1) -> Scenario:
            s = Scenario(checks=[Check("test", 1, app, ago(5)), Check("test", None, status, ago(1)), Check("test", 2, status, ago(1))])
            s.facts["required"] = [("test", needs)]
            return s

        for status in ("failed", "running", "ok"):
            self.assertIsNotNone(both("ok", status).decide().ask, status)
            self.check(both("failed", status), "pending", "Waits for CI: test did not pass")
            self.check(both("running", status), "pending", "Waits for CI: test not finished")
        self.check(both("ok", "failed", None), "pending", "Waits for CI: test did not pass")  # no app is named
        for checks in ([Check("test", 1, "ok", ago(5)), Check("test", 1, "running", None)], [Check("test", 1, "running", None), Check("test", 1, "ok", ago(5))]):
            self.check(Scenario(checks=checks), "pending", "Waits for CI: test not finished")  # queued again, no time yet
        self.assertIsNotNone(Scenario(checks=[Check("test", 1, "failed", None), Check("test", 1, "ok", ago(5))]).decide().ask)
        self.check(Scenario(checks=[Check("test", None, "failed", ago(5)), Check("test", 2, "ok", ago(1))]), "pending", "Waits for CI: test did not pass")

    def test_checks_that_are_not_ci(self) -> None:
        names = ["bot-review", "review-threads", "CodeRabbit", "cubic \u00b7 AI code reviewer"]
        s = Scenario(checks=[Check("test", 1, "ok", ago(5))] + [Check(n, None, "failed", ago(5)) for n in names])
        s.facts["required"] = [("test", 1), ("bot-review", None), ("review-threads", None)]
        self.assertIsNotNone(s.decide().ask)

    def test_a_release_branch_requires_nothing_so_every_check_counts(self) -> None:
        s = Scenario(base="release/2.0", checks=[Check("lint", 1, "failed", ago(5)), Check("CodeRabbit", 3, "failed", ago(5))])
        self.check(s, "pending", "Waits for CI: lint did not pass")
        s.pr.checks[0].state = "ok"
        self.assertIsNotNone(s.decide().ask)

    def test_the_last_push_is_fresh(self) -> None:
        self.check(Scenario(pushed=3), "pending", "Waits until 12:02 UTC for more pushes")
        self.check(Scenario(ready=ago(1)), "pending", "Waits until 12:04 UTC")

    def test_in_the_merge_queue(self) -> None:
        self.check(Scenario(in_queue=True), "pending", "In the merge queue without")

    def test_a_bots_own_check_is_running(self) -> None:
        self.check(Scenario().run(CODERABBIT, CR_DONE, 5), "pending", "CodeRabbit is reviewing (since 11:55 UTC)")
        self.check(Scenario().run(CUBIC, CUBIC_DONE, 44), "pending", "cubic is reviewing")
        self.check(Scenario().run(CODERABBIT, CR_DONE, 44), "pending", "CodeRabbit is reviewing")
        self.check(Scenario().codex(OLD, 5, "running"), "pending", "Codex is reviewing")
        self.check(Scenario().says(CODERABBIT, CR_IN_PROGRESS, 90, edited=2), "pending", "CodeRabbit is reviewing")

    def test_a_queued_check_counts_from_the_request(self) -> None:
        def queued(asked: float, commit: str = HEAD) -> Scenario:
            s = Scenario(pushed=120).asks("cubic", asked)
            s.pr.runs[CUBIC].append(Run(commit, "QUEUED", "", "", "", "", None, None, id=5))
            return s
        self.check(queued(30), "pending", "cubic is reviewing (since 11:30 UTC)")
        self.assertIsNotNone(queued(46).decide().ask)  # given up like any other
        self.assertIsNotNone(queued(30, OLD).decide().ask)  # left over on an earlier commit
        s = Scenario(pushed=20)
        s.pr.runs[CUBIC].append(Run(HEAD, "QUEUED", "", "", "", "", None, None, id=5))
        self.check(s, "pending", "cubic is reviewing (since 11:40 UTC)")  # nobody asked: from the push

    def test_a_check_that_never_ended(self) -> None:
        self.assertIsNotNone(Scenario().run(CUBIC, CUBIC_DONE, 46).run(CODERABBIT, CR_DONE, 46).decide().ask)

    def test_a_push_during_a_review(self) -> None:
        s = Scenario(pushed=8).run(CODERABBIT, CR_DONE, 12, commit=OLD)
        self.check(s, "pending", "CodeRabbit is reviewing")
        s = Scenario(pushed=8).asks("codex", 9)  # asked for the commit before
        self.check(s, "pending", "Asked Codex at 11:51 UTC")
        # That review ends: now the new commits, from the same bot.
        s = Scenario(pushed=8).asks("coderabbit", 13).run(CODERABBIT, CR_DONE, 12, 6, commit=OLD)
        s.free["coderabbit"] = (ago(1), "")
        self.check(s, "pending", "Asked CodeRabbit", "@coderabbitai review")

    def test_a_request_by_hand_is_waited_for(self) -> None:
        self.check(Scenario().says(ME, "@codex review for races", 4), "pending", "Asked Codex at 11:56 UTC")
        self.check(Scenario().says("a-maintainer", "Please:\r\n@coderabbitai full review\r\nThanks", 4), "pending", "Asked CodeRabbit")
        self.check(Scenario().says(ME, "@cubic-dev-ai", 4), "pending", "Asked cubic")

    def test_words_that_are_no_request(self) -> None:
        for text in ("@coderabbitai On the review note: agreed", "> @coderabbitai review", "@coderabbitai reviews remaining?",
                     "@coderabbitai review please", "```\n@coderabbitai review\n```", "@coderabbitai resume",
                     "@codex security review", "@cubic-dev-ai why is this wrong?", "see @codex review"):
            self.assertIsNotNone(Scenario().says(ME, text, 4).decide().ask, text)

    def test_a_bot_does_not_ask(self) -> None:
        # Even one that GitHub calls a member, or that carries the router's own name.
        for login, association in (("some-app", "MEMBER"), (ME, "NONE")):
            s = Scenario().says(login, "@codex review", 4)
            s.pr.comments[-1].bot, s.pr.comments[-1].association = True, association
            self.assertIsNotNone(s.decide().ask, login)

    def test_a_request_from_outside_the_organization(self) -> None:
        s = Scenario().says("stranger", "@codex review", 4, association="NONE").says("stranger", "@coderabbitai review", 20, association="NONE")
        self.check(s, "pending", "Asked CodeRabbit", "@coderabbitai review")
        self.assertIsNotNone(Scenario().says(CUBIC, "@cubic-dev-ai review", 4).decide().ask)


class Falling(Case):
    """From one bot to the next, and round again."""

    def test_the_order(self) -> None:
        self.check(Scenario(), "pending", "Asked CodeRabbit at 12:00 UTC", "@coderabbitai review")
        self.check(Scenario().limited(20).asks("coderabbit", 21), "pending", "Asked cubic", "@cubic-dev-ai review this PR")
        s = Scenario().limited(20).asks("coderabbit", 21).run(CUBIC, CUBIC_LIMITED, 50, 50)
        d = self.check(s, "pending", "Asked Codex", "@codex review")
        self.assertEqual(d.log, ["CodeRabbit is out of reviews", "cubic is out of lines this month"])

    def test_the_order_is_configurable(self) -> None:
        s = Scenario()
        s.facts["order"] = ["codex"]
        self.check(s, "pending", "Asked Codex", "@codex review")

    def test_an_automatic_review_that_was_refused_counts(self) -> None:
        self.check(Scenario().run(CODERABBIT, CR_LIMITED, 59, 59).limited(59, 70), "pending", "Asked cubic", "@cubic-dev-ai review this PR")

    def test_an_automatic_review_that_was_skipped_can_still_be_asked_for(self) -> None:
        for raw in (CR_SKIPPED, CR_MANUAL):
            self.check(Scenario().run(CODERABBIT, raw, 59, 59), "pending", "Asked CodeRabbit", "@coderabbitai review")
        # The same answer to a request is a no.
        self.check(Scenario().run(CODERABBIT, CR_SKIPPED, 19, 19).asks("coderabbit", 20), "pending", "Asked cubic", "@cubic-dev-ai review this PR")

    def test_no_answer(self) -> None:
        self.check(Scenario().asks("coderabbit", 9), "pending", "Asked CodeRabbit")
        self.check(Scenario().asks("coderabbit", 11), "pending", "Asked cubic", "@cubic-dev-ai review this PR")

    def test_started_and_never_finished(self) -> None:
        s = Scenario().asks("cubic", 44).says(CUBIC, CUBIC_STARTED, 43.9)
        self.check(s, "pending", "Asked cubic at 11:16 UTC")
        s = Scenario().asks("cubic", 46).says(CUBIC, CUBIC_STARTED, 45.9)
        s.facts["order"] = ["cubic", "codex"]
        self.check(s, "pending", "Asked Codex", "@codex review")
        self.assertEqual(s.views()["cubic"].answer.why, "did not finish")

    def test_cubic_would_not_start(self) -> None:
        s = Scenario().asks("cubic", 20).says(CUBIC, CUBIC_WONT, 19.9)
        s.facts["order"] = ["cubic", "codex"]
        self.assertEqual(self.check(s, "pending", "Asked Codex", "@codex review").log, ["cubic would not start a review"])

    def test_cubic_does_not_read_a_merge_commit(self) -> None:
        s = Scenario(commits=[Commit(OLD, [OLDER], ME), Commit(HEAD, [OLD, MAIN], ME)])
        s.facts["order"] = ["cubic", "codex"]
        self.check(s, "pending", "Asked Codex", "@codex review")
        self.assertEqual(s.run(CUBIC, CUBIC_MERGE, 50, 50).views()["cubic"].answer.why, "does not read merge commits")

    def test_a_large_change_skips_cubic_only(self) -> None:
        s = Scenario(files=[("src/a.py", 3001)]).limited(20).asks("coderabbit", 21)
        self.check(s, "pending", "Asked Codex", "@codex review")
        s = Scenario(files=[("src/a.py", 2999), ("src/generated/b.py", 9000)]).limited(20).asks("coderabbit", 21)
        self.check(s, "pending", "Asked cubic", "@cubic-dev-ai review this PR")

    def test_codex_refuses(self) -> None:
        s = Scenario().asks("codex", 20).says(CODEX, "You have reached your Codex usage limits for code reviews.", 19)
        s.facts["order"] = ["codex"]
        self.check(s, "pending", "No review bot is free. Codex is asked again after 12:41 UTC")
        self.assertEqual(bots.codex_free_at([s.pr], NOW)[0], ago(19) + timedelta(hours=3))
        s.codex(OLD, 5)  # it finished one since
        self.assertIsNone(bots.codex_free_at([s.pr], NOW))

    def test_codex_is_not_set_up(self) -> None:
        s = Scenario().asks("codex", 20).says(CODEX, "To use Codex here, create a Codex account and connect to GitHub.", 19)
        s.facts["order"] = ["codex", "coderabbit"]
        d = self.check(s, "pending", "Asked CodeRabbit", "@coderabbitai review")
        self.assertEqual(d.faults, ["Codex is not set up for the account that asked"])
        self.assertEqual(bots.codex_free_at([s.pr], NOW)[1].kind, "setup")

    def test_codex_says_it_is_no_longer_at_it(self) -> None:
        for status in ("failed", "cancelled", "a_new_word"):
            s = Scenario(pushed=30).asks("codex", 6).codex(HEAD, 5, status)
            s.facts["order"] = ["codex", "coderabbit"]
            self.check(s, "pending", "Asked CodeRabbit", "@coderabbitai review")
            self.assertEqual(s.views()["codex"].answer.why, "stopped before the end")
            self.assertIsNone(bots.codex_free_at([s.pr], NOW))  # says nothing about other pull requests
        for status in ("running", "in_progress", "queued", "pending"):
            self.check(Scenario(pushed=30).asks("codex", 6).codex(HEAD, 5, status), "pending", "Codex is reviewing")

    def test_the_words_under_a_codex_review_are_no_refusal(self) -> None:
        words = "To use Codex here, create a Codex account and connect to GitHub."
        self.assertEqual(Scenario().says(CODEX, words, 10).views()["codex"].answer.kind, "setup")
        s = Scenario().codex(OLD, 10)
        s.pr.comments[0].body += f"\n{words}"
        self.assertIsNone(s.views()["codex"].answer)
        self.assertIsNone(bots.codex_free_at([s.pr], NOW))

    def test_the_latest_codex_review_of_a_shared_commit_counts(self) -> None:
        prs = [Scenario(number=1).codex(HEAD, 60).pr, Scenario(number=2).codex(HEAD, 120).pr,
               Scenario(number=3).says(CODEX, "You have reached your Codex usage limits for code reviews.", 90).pr]
        self.assertIsNotNone(bots.codex_free_at(prs[1:], NOW))
        for order in (prs, [prs[1], prs[0], prs[2]]):
            self.assertIsNone(bots.codex_free_at(order, NOW))  # it reviewed after it refused
        s = Scenario().codex(HEAD, 60).codex(HEAD, 120)
        for _ in range(2):
            self.assertEqual(s.views()["codex"].read[HEAD], ago(60))
            s.pr.comments.reverse()

    def test_all_refuse_then_coderabbit_again(self) -> None:
        def refused(minutes: int) -> Scenario:
            s = Scenario().limited(20, minutes).asks("coderabbit", 21).run(CUBIC, CUBIC_LIMITED, 50, 50)
            s.free["codex"] = (NOW + timedelta(hours=2), "is out of reviews")
            return s
        self.check(refused(49), "pending", "No review bot is free. CodeRabbit is asked again after 12:29 UTC")
        self.check(refused(19), "pending", "Asked CodeRabbit", "@coderabbitai review")

    def test_patience(self) -> None:
        def limited(minutes: int, patience: int) -> Scenario:
            s = Scenario().limited(20, 20 + minutes).asks("coderabbit", 21)
            s.facts["patience"] = timedelta(minutes=patience)
            return s
        self.check(limited(10, 0), "pending", "Asked cubic", "@cubic-dev-ai review this PR")
        self.check(limited(10, 9), "pending", "Asked cubic", "@cubic-dev-ai review this PR")
        self.check(limited(10, 10), "pending", "Waits for CodeRabbit, free again after 12:10 UTC")
        self.check(limited(0, 10), "pending", "Asked CodeRabbit", "@coderabbitai review")
        s = Scenario()  # not for a later bot while an earlier one is free
        s.free, s.facts = {"coderabbit": (NOW + timedelta(minutes=5), "")}, {"order": ["cubic", "coderabbit"], "patience": timedelta(minutes=10)}
        self.check(s, "pending", "Asked cubic", "@cubic-dev-ai review this PR")

    def test_only_cubic_is_left_and_it_is_weeks_away(self) -> None:
        s = Scenario(files=[("Cargo.lock", 2), ("src/generated/x.py", 1), ("src/a.go", 1)]).run(CUBIC, CUBIC_LIMITED, 50, 50)
        s.facts["order"] = ["cubic"]
        self.check(s, "pending", "cubic is asked again after 7 January 2027")

    def test_tries_end(self) -> None:
        s = Scenario(pushed=2000)
        for i in range(8):
            s.asks("coderabbit", 1000 - i * 100)
        s.limited(299).free = {"cubic": (NOW + timedelta(days=9), "is out of lines this month")}
        for i in range(3):
            s.asks("codex", 290 - i * 90)
        self.check(s, "pending", "No review bot is free. cubic is asked again")
        s.facts["order"] = ["coderabbit", "codex"]
        self.check(s, "failure", "No review bot will read this commit")
        s.pr.pushed = ago(60)  # a new push starts over
        self.assertIsNotNone(s.decide().ask)

    def test_the_bot_that_reviewed_before_goes_first(self) -> None:
        s = Scenario().run(CUBIC, CUBIC_DONE, 300, 290, OLD)
        self.check(s, "pending", "Asked cubic", "@cubic-dev-ai incremental review")
        self.check(s.asks("cubic", 20).run(CUBIC, CUBIC_LIMITED, 19, 19), "pending", "Asked CodeRabbit", "@coderabbitai review")
        # Codex reads everything again each time, so having read it before is no reason to go first.
        self.check(Scenario().codex(OLD, 200), "pending", "Asked CodeRabbit", "@coderabbitai review")
        s = Scenario().run(CUBIC, CUBIC_DONE, 300, 290, OLDER).codex(OLD, 200)
        self.check(s, "pending", "Asked cubic", "@cubic-dev-ai incremental review")
        s = Scenario(reviewers=[(CUBIC, ago(400))])  # what it read is gone after a force-push
        self.check(s, "pending", "Asked cubic", "@cubic-dev-ai review this PR")
        s = Scenario(pushed=95).run(CUBIC, CUBIC_DONE, 300, 290, OLD).asks("cubic", 90).says(CUBIC, "I cannot find the last review.", 89)
        s.facts["order"] = ["cubic"]  # new commits only came to nothing: next time all of it
        self.check(s, "pending", "Asked cubic", "@cubic-dev-ai review this PR")

    def test_one_coderabbit_request_per_author_and_repository(self) -> None:
        s = Scenario()
        s.facts["coderabbit_busy_with"] = "repo#6"
        self.check(s, "pending", "Next in line for CodeRabbit, after repo#6")


class Large(Case):
    """Over the limit, a pull request is Codex's alone."""

    def large(self, count: int = 1001, limit: int = 1000, **over: Any) -> Scenario:
        s = Scenario(**{"files": [("src/a.py", count)], **over})
        s.facts["large"] = limit
        return s

    def test_straight_to_codex(self) -> None:
        d = self.check(self.large(), "pending", "Asked Codex", "@codex review")
        self.assertEqual(d.log, ["over 1,000 changed lines: Codex only"])
        self.check(self.large(1000), "pending", "Asked CodeRabbit", "@coderabbitai review")  # more than, not as many as
        self.check(self.large(5000, 0), "pending", "Asked CodeRabbit", "@coderabbitai review")  # the rule is off

    def test_lock_and_generated_files_do_not_count(self) -> None:
        s = self.large(files=[("src/a.py", 1000), ("Cargo.lock", 9000), ("src/generated/b.py", 9000)])
        self.check(s, "pending", "Asked CodeRabbit", "@coderabbitai review")
        self.check(self.large(files=[("src/a.py", 900), ("tests/a.py", 101)]), "pending", "Asked Codex", "@codex review")

    def test_files_that_are_not_known_count_in_full(self) -> None:
        self.check(self.large(files=[], lines=1001), "pending", "Asked Codex", "@codex review")
        self.check(self.large(files=[], lines=1000), "pending", "Asked CodeRabbit", "@coderabbitai review")

    def test_no_other_bot_when_codex_is_out(self) -> None:
        s = self.large(pushed=300).asks("codex", 200).says(CODEX, "You have reached your Codex usage limits for code reviews.", 199)
        s.free["codex"] = (NOW + timedelta(minutes=41), "is out of reviews")
        self.check(s, "pending", "Over 1,000 lines, so Codex only (or an owner's bot-review-override). Codex is out of reviews, next try after 12:41 UTC")
        s = self.large(pushed=1000)
        for at in (900, 600, 300):
            s.asks("codex", at)
        self.check(s, "pending", "Over 1,000 lines, so Codex only (or an owner's bot-review-override). Codex did not answer (3 tries)")

    def test_a_review_that_another_bot_finished_is_the_one_review(self) -> None:
        self.check(self.large().run(CODERABBIT, CR_DONE, 20, 10), "success", "CodeRabbit read this commit")
        self.check(self.large().run(CUBIC, CUBIC_DONE, 20, 10), "success", "cubic read this commit")
        self.check(self.large().run(CODERABBIT, CR_DONE, 5), "pending", "CodeRabbit is reviewing")

    def test_growing_and_shrinking(self) -> None:
        s = self.large().run(CODERABBIT, CR_DONE, 300, 290, OLD)
        self.check(s, "pending", "Asked Codex", "@codex review")
        s = self.large(10).codex(OLD, 200)
        self.check(s, "pending", "Asked CodeRabbit", "@coderabbitai review")

    def test_without_codex_the_usual_order(self) -> None:
        s = self.large()
        s.facts["order"] = ["coderabbit", "cubic"]
        d = self.check(s, "pending", "Asked CodeRabbit", "@coderabbitai review")
        self.assertIn("Codex is not in use: the usual order", d.log[0])

    def test_an_outside_contributor_still_gets_coderabbit(self) -> None:
        s = self.large(cross=True, author="outside-contributor", association="CONTRIBUTOR")
        self.check(s, "pending", "Asked CodeRabbit", "@coderabbitai review")
        self.check(s.limited(20, 49).asks("coderabbit", 21), "pending", "No review bot is free. CodeRabbit is asked again")


class Exempt(Case):
    def dependabot(self, commits: list[Commit] | None = None, **over: Any) -> Scenario:
        signed = {"signed": True} if "signed" in Commit.__dataclass_fields__ else {}
        commits = commits or [Commit(OLD, [MAIN], "dependabot", **signed), Commit(HEAD, [OLD, MAIN], ME)]
        s = Scenario(**{"author": "dependabot", "author_bot": True, "commits": commits, **over})
        s.facts = {"in_base": lambda sha: sha == MAIN, "merge_changes": lambda sha: [] if sha == HEAD else None}
        return s

    def test_dependabot(self) -> None:
        self.check(self.dependabot(), "success", "Dependabot")
        self.assertEqual(self.dependabot(author_bot=False).decide().state, "pending")  # a user of that name
        self.assertEqual(self.dependabot(all_commits=False).decide().state, "pending")
        s = self.dependabot()
        s.pr.commits[0].author = ME  # a person pushed to its branch
        self.assertEqual(s.decide().state, "pending")

    def test_a_merge_with_something_new_in_it_on_dependabots_branch(self) -> None:
        for fact in ({"merge_changes": lambda sha: ["package.json"]}, {"merge_changes": lambda sha: None}, {"in_base": lambda sha: False}):
            s = self.dependabot()
            s.facts.update(fact)
            self.assertEqual(s.decide().state, "pending")
        many = [Commit(str(i) * 40, [str(i - 1) * 40, MAIN], ME) for i in range(1, 7)]
        s = self.dependabot([Commit("0" * 40, [MAIN], "dependabot", True), *many])
        s.facts["merge_changes"] = lambda sha: []
        self.assertEqual(s.decide().state, "pending")  # more merges than it looks through

    def test_a_dependabot_commit_without_githubs_signature(self) -> None:
        s = self.dependabot()
        s.pr.commits[0].signed = False
        self.assertEqual(s.decide().state, "pending")

    def test_a_release_without_known_commits_is_reviewed(self) -> None:
        self.check(Scenario(head_ref="release/2.0"), "pending", "Asked CodeRabbit", "@coderabbitai review")

    def test_a_release_of_reviewed_commits(self) -> None:
        def release(*origins: tuple[str, list[str], list[int]], changed: Any = (), **over: Any) -> decide_module.Decision:
            s = Scenario(head_ref="release/2.0", **over)
            s.facts = {"origins": lambda: [snapshot.Origin(Commit(o, p, ""), n) for o, p, n in origins],
                       "in_base": lambda sha: sha == MAIN, "merge_changes": lambda sha: changed}
            return s.decide()
        good = [(OLDER, [MAIN], [3]), (OLD, [OLDER], [4])]
        self.assertEqual(release(*good).why, "Exempt: a release: each commit passed bot-review on its own pull request")
        self.assertEqual(release(*good, (HEAD, [OLD, MAIN], [])).state, "success")  # main merged in, nothing added
        self.assertEqual(release(*good, (HEAD, [OLD, MAIN], []), changed=["src/a.py"]).state, "pending")  # a merge that adds something
        self.assertEqual(release(*good, (HEAD, [OLD], [])).state, "pending")  # pushed straight to the branch
        self.assertEqual(release(*good, (HEAD, [OLD], [7])).state, "pending")  # its own pull request is no evidence
        self.assertEqual(release(*good, cross=True).state, "pending")
        self.assertEqual(release(*good, base="release/3.0").state, "pending")

    def test_only_files_both_bots_ignore(self) -> None:
        self.check(Scenario(files=[("Cargo.lock", 9), ("a/generated/b.c", 9)]), "success", "set to ignore")
        # One of them had another name before, which GitHub does not list.
        self.check(Scenario(files=[("Cargo.lock", 9), ("a/generated/b.c", 0)], renamed=True), "pending", "Asked Codex", "@codex review")
        self.assertEqual(Scenario(files=[]).decide().state, "pending")
        # One bot ignores them, another reads them: ask that one.
        self.check(Scenario(files=[("tests/a.py", 9)]), "pending", "Asked CodeRabbit", "@coderabbitai review")
        self.check(Scenario(files=[("yarn.lock", 9)]), "pending", "Asked cubic", "@cubic-dev-ai review this PR")
        s = Scenario(files=[("tests/a.py", 9)]).limited(20).asks("coderabbit", 21)
        self.check(s, "pending", "Asked Codex", "@codex review")

    def test_an_outside_contributor_gets_coderabbit_only(self) -> None:
        over: dict[str, Any] = dict(cross=True, author="outside-contributor", association="CONTRIBUTOR")
        self.check(Scenario(**over), "pending", "Asked CodeRabbit", "@coderabbitai review")
        self.check(Scenario(**over).limited(20, 49).asks("coderabbit", 21), "pending", "No review bot is free. CodeRabbit is asked again after 12:29 UTC")
        self.check(Scenario(**over).run(CUBIC, CUBIC_DONE, 300, 290, OLD), "pending", "Asked CodeRabbit", "@coderabbitai review")
        self.assertTrue(Scenario(cross=True, association="MEMBER").pr.trusted)

    def test_a_bots_pull_request_skips_cubic(self) -> None:
        s = Scenario(author="some-app", author_bot=True)
        s.facts["order"] = ["cubic", "codex"]
        self.check(s, "pending", "Asked Codex", "@codex review")


class Override(Case):
    def review(self, author: str = OWNER, at: float = 5, body: str = OVERRIDE, state: str = "COMMENTED", commit: str = HEAD, edited: bool = False,
               **over: Any) -> Scenario:
        return Scenario(reviews=[Review("PRR_1", author, state, ago(at), edited, body, commit)], **over)

    def test_by_the_code_owner(self) -> None:
        self.check(self.review("Code-Owner"), "success", f"Override: {OVERRIDE} in a review by Code-Owner")
        self.check(self.review(state="APPROVED", body=f"{OVERRIDE} \t\r\n\r\nFine by me.\r\nThanks"), "success", "Override")
        self.check(self.review(body=f"\r\n \n\n{OVERRIDE}"), "success", "Override")
        self.assertEqual(self.review(in_queue=True).decide().state, "success")

    def test_by_anyone_else(self) -> None:
        self.assertEqual(self.check(self.review(ME), "pending", "Asked", "@coderabbitai review").log, [f"{OVERRIDE} ignored: {ME} is not a code owner"])

    def test_of_another_commit(self) -> None:
        # Whatever the times say: a head can be a commit that existed before.
        for commit in (OLD, ""):
            self.assertEqual(self.review(at=1, commit=commit).decide().state, "pending")

    def test_reviews_that_do_not_count(self) -> None:
        for state in ("DISMISSED", "CHANGES_REQUESTED", "PENDING"):
            self.assertEqual(self.review(state=state).decide().state, "pending", state)

    def test_only_the_first_line(self) -> None:
        for body in (f"> {OVERRIDE}", f"no {OVERRIDE} here", f"{OVERRIDE}.", f"`{OVERRIDE}`", f"{OVERRIDE} x\n{OVERRIDE}", f"Fine by me.\n{OVERRIDE}",
                     f" {OVERRIDE}", f"\n\t{OVERRIDE}", f"    {OVERRIDE}\n", f"\u00a0{OVERRIDE}", f"```\n{OVERRIDE}\n```", f"~~~\n{OVERRIDE}\n~~~", f"  ```\n{OVERRIDE}\n  ```",
                     f"```\n{OVERRIDE}", f"<!--\n{OVERRIDE}\n-->", f"<pre>\n{OVERRIDE}\n</pre>", f"{OVERRIDE}-not", f"x{OVERRIDE}"):
            d = self.review(body=body).decide()
            self.assertEqual((d.state, d.log), ("pending", [f"{OVERRIDE} ignored: {OWNER} wrote it where it is not the first line of the review"]), body)
        self.assertEqual(self.review(body="Fine by me.").decide().log, [])

    def test_before_the_base_branch_changed(self) -> None:
        self.assertIn("before the base branch changed", self.review(at=30, base_since=ago(20)).decide().log[0])
        self.assertEqual(self.review(at=10, base_since=ago(20)).decide().state, "success")

    def test_who_edited_it(self) -> None:
        for editors, state in (([OWNER], "success"), ([OWNER, OWNER], "success"), ([ME], "pending"), ([OWNER, ME, OWNER], "pending"), ([], "pending"),
                               ([""], "pending"), (None, "pending")):
            s = self.review(edited=True)
            s.facts["editors"] = lambda review: editors
            self.assertEqual(s.decide().state, state, editors)
        self.assertIn("not the only one who edited it", s.decide().log[0])

    def test_a_later_review_does_not_hide_it(self) -> None:
        s = self.review(at=20)
        s.pr.reviews.append(Review("PRR_2", ME, "COMMENTED", ago(3), False, OVERRIDE, HEAD))
        self.assertEqual(s.decide().state, "success")


class Quota(Case):
    def test_waits_as_quoted(self) -> None:
        cases = {"Next included review available in 36 minutes.": 36 * 60, "Next included review available in 1 minute.": 60,
                 "Next included review available in 20 seconds.": 20, "next included review will be available in 49 minutes.": 49 * 60,
                 "Next included review available in 1 hour and 5 minutes.": 65 * 60, "Next included review available in 2 hours.": 7200}
        for text, seconds in cases.items():
            self.assertEqual(bots.wait_quoted(text), timedelta(seconds=seconds), text)
        for text in ("Next included review available in a while.", "", "Next included review available in ."):
            self.assertIsNone(bots.wait_quoted(text), text)

    def test_cubic_holds_everywhere_until_its_day(self) -> None:
        refused = Scenario("one").run(CUBIC, CUBIC_LIMITED, 60, 60).pr
        day = datetime(2027, 1, 7, tzinfo=timezone.utc)
        self.assertEqual(bots.cubic_free_at([refused, Scenario("two").pr], [], NOW), day)
        self.assertEqual(bots.cubic_free_at([], refused.runs[CUBIC], NOW), day)  # known from a merged one
        self.assertIsNone(bots.cubic_free_at([refused], [], day))
        self.assertIsNone(bots.cubic_free_at([refused, Scenario("two").run(CUBIC, CUBIC_DONE, 30, 20).pr], [], NOW))
        said = Scenario().says(CUBIC, "Couldn't start the review: line limit. Reviews resume on 9 January 2027", 5).pr
        self.assertEqual(bots.cubic_free_at([refused, said], [], NOW), datetime(2027, 1, 9, tzinfo=timezone.utc))
        self.assertIsNone(bots.resume_date("Reviews resume on 41 Smarch 2027"))

    def test_coderabbit_is_per_author_and_repository(self) -> None:
        free = bots.coderabbit_free_at([Scenario("one").limited(10).pr, Scenario("two", author="b").run(CODERABBIT, CR_DONE, 20, 10).pr,
                                        Scenario("three").limited(90).pr], NOW)
        self.assertEqual(free, {("one", ME): ago(10) + timedelta(minutes=36), ("two", "b"): NOW + timedelta(minutes=40)})

    def test_coderabbit_says_some_are_left(self) -> None:
        note = "<!-- summarize by coderabbit.ai -->\n**Included review availability:** Your plan provides up to 3 included reviews per hour; 2 remain after this review."
        self.assertEqual(bots.coderabbit_free_at([Scenario().run(CODERABBIT, CR_DONE, 20, 10).says(CODERABBIT, note, 10).pr], NOW), {})

    def test_coderabbit_messages(self) -> None:
        s = Scenario()
        for i in range(20):
            s.asks("coderabbit", 59 - i)
        self.assertEqual(bots.coderabbit_messages_free_at([s.pr], ME, NOW), NOW + timedelta(minutes=1))
        s.pr.comments.pop()
        self.assertIsNone(bots.coderabbit_messages_free_at([s.pr], ME, NOW))

    def test_a_request_in_a_code_block_is_a_quotation(self) -> None:
        ask = "@coderabbitai review"
        for quoted in (f"~~~\n{ask}\n~~~", f"````\n```\n{ask}\n```\n````", f"- x\n  ```\n  {ask}\n  ```", f"```\n{ask}", f"```text\n{ask}\n```",
                       f"~~~ a`b\n{ask}\n~~~", f"```\n~~~\n{ask}\n```", f"```\n``` x\n{ask}\n```", f"````\n```\n{ask}"):
            self.assertFalse(BOTS["coderabbit"].asked_in(quoted), quoted)
        for real in (f"```\nx\n```\n{ask}", f"```x```\n{ask}", f"~~~\nx\n~~~~  \n{ask}", f"``\n{ask}\n``", f"    ```\n{ask}",
                     f"{ask}\n```\nx\n```", f"```\r\nx\r\n```\r\n{ask}"):
            self.assertTrue(BOTS["coderabbit"].asked_in(real), real)

    def test_a_silent_bot_is_left_alone_everywhere(self) -> None:
        silent = Scenario("one").asks("codex", 30).views()["codex"]
        self.assertEqual(bots.down_until([silent, Scenario("two").views()["codex"]], NOW), ago(30) + timedelta(hours=2))
        self.assertIsNone(bots.down_until([silent, Scenario("two").codex(OLD, 5).views()["codex"]], NOW))
        self.assertIsNone(bots.down_until([Scenario("one").asks("codex", 130).views()["codex"]], NOW))
        self.assertIsNone(bots.down_until([Scenario().views()["codex"]], NOW))

    def test_the_usage_note_of_a_review_that_ran_anyway(self) -> None:
        note = real_comment("worldinmotion-390", CODERABBIT, "currently reached")
        self.assertEqual(Scenario().asks("coderabbit", 20).says(CODERABBIT, note, 19).views()["coderabbit"].answer.until, NOW + timedelta(minutes=30))
        self.assertIsNone(Scenario().asks("coderabbit", 20).says(CODERABBIT, note, 19).run(CODERABBIT, CR_DONE, 18).views()["coderabbit"].answer)


    def test_the_message_limit_holds_for_the_request_it_answered(self) -> None:
        note = CR_CHAT_LIMIT.replace("2026-12-20 02:12:09", "2026-12-26 12:40:00")
        s = Scenario().asks("coderabbit", 5).says(CODERABBIT, note, 4)
        self.assertEqual((s.views()["coderabbit"].answer.why, s.views()["coderabbit"].answer.until), ("takes no more messages this hour", NOW + timedelta(minutes=40)))
        self.check_next(s, "@cubic-dev-ai review this PR")

    def check_next(self, s: Scenario, ask: str) -> None:
        d = s.decide()
        self.assertEqual(d.ask.body if d.ask else d.why, ask)

    def test_a_review_that_stopped(self) -> None:
        for conclusion in ("FAILURE", "CANCELLED", "TIMED_OUT"):
            s = Scenario().asks("coderabbit", 20).run(CODERABBIT, {**CR_SKIPPED, "conclusion": conclusion, "title": "x"}, 19, 15)
            self.assertEqual(s.views()["coderabbit"].answer.why, "stopped before the end")
            self.check_next(s, "@cubic-dev-ai review this PR")

    def test_a_named_time_and_a_short_one(self) -> None:
        s = Scenario().asks("coderabbit", 3).limited(2, 1)  # one minute, which has passed: still not at once
        s.facts["order"] = ["coderabbit"]
        self.check_next(s, "No review bot is free. CodeRabbit is asked again after 12:03 UTC")

    def test_an_answer_about_an_earlier_head_is_none_about_this_one(self) -> None:
        s = Scenario(pushed=30).asks("coderabbit", 50).run(CODERABBIT, CR_LIMITED, 49, 49, OLD)
        self.assertIsNone(s.views()["coderabbit"].answer)
        self.assertEqual(s.views()["coderabbit"].tries, 0)

    def test_a_check_run_on_an_earlier_commit_after_the_push(self) -> None:
        s = Scenario(pushed=30).run(CODERABBIT, CR_LIMITED, 29, 28, OLD)
        self.assertIsNone(s.views()["coderabbit"].answer)


class Parsing(unittest.TestCase):
    """GitHub's answers, field by field where a wrong reading would be quiet."""

    def parse(self, **changes: Any) -> PullRequest:
        node = copy.deepcopy(PULLS["district-android-253"])
        node.update(changes)
        return snapshot.parse_pr("district-android", "main", node, NOW)

    def test_when_the_head_arrived(self) -> None:
        node = copy.deepcopy(PULLS["district-android-253"])
        head = node["headRefOid"]
        push = {"__typename": "HeadRefForcePushedEvent", "createdAt": "2026-12-25T10:00:00Z", "afterCommit": {"oid": head}}
        self.assertEqual(self.parse(timelineItems={"nodes": [push]}).pushed.isoformat(), "2026-12-25T10:00:00+00:00")
        suites = min(s["createdAt"] for s in node["head"]["nodes"][0]["commit"]["checkSuites"]["nodes"])
        push["afterCommit"] = {"oid": OLD}  # that push made another head
        self.assertEqual(self.parse(timelineItems={"nodes": [push]}).pushed, snapshot.when(suites))
        push["afterCommit"] = None  # gone
        self.assertEqual(self.parse(timelineItems={"nodes": [push]}).pushed, snapshot.when(suites))
        self.assertEqual(self.parse(head={"nodes": []}, timelineItems=None).pushed, snapshot.when(node["createdAt"]))
        ready = {"__typename": "ReadyForReviewEvent", "createdAt": "2026-12-26T01:00:00Z"}
        self.assertEqual(self.parse(timelineItems={"nodes": [ready]}).ready.isoformat(), "2026-12-26T01:00:00+00:00")

    def test_reviews(self) -> None:
        pr = self.parse()
        self.assertEqual([(x.author, x.state, x.commit == pr.head, x.edited) for x in pr.reviews],
                         [(ME, "COMMENTED", False, False), (ME, "COMMENTED", True, False), ("seandean", "APPROVED", True, False)])
        self.assertTrue(all(login == CODERABBIT for login, _ in pr.reviewers) and pr.reviewers)
        edited = {**PULLS["district-android-253"]["reviews"]["nodes"][-1], "lastEditedAt": "2026-12-26T01:00:00Z", "commit": None}
        self.assertEqual([(x.edited, x.commit) for x in self.parse(reviews={"nodes": [edited, {**edited, "author": None}]}).reviews], [(True, "")])

    def test_the_last_base_change_of_either_kind(self) -> None:
        by_hand = {"__typename": "BaseRefChangedEvent", "createdAt": "2026-12-26T01:00:00Z"}
        by_github = {"__typename": "AutomaticBaseChangeSucceededEvent", "createdAt": "2026-12-26T02:00:00Z"}
        self.assertIsNone(self.parse().base_since)
        for events, hour in (([by_hand], 1), ([by_github], 2), ([by_github, by_hand], 2)):
            self.assertEqual(self.parse(timelineItems={"nodes": events}).base_since, datetime(2026, 12, 26, hour, tzinfo=timezone.utc))
        self.assertIsNone(self.parse(timelineItems={"nodes": [by_github]}).retargeted)  # the reviews it has still count
        # Also when later events pushed it out of the list of all kinds.
        self.assertEqual(self.parse(moves={"nodes": [by_hand]}).retargeted, datetime(2026, 12, 26, 1, tzinfo=timezone.utc))
        self.assertIn("moves: timelineItems(last: 100, itemTypes: [BASE_REF_CHANGED_EVENT,", snapshot.PR_FRAGMENT)

    def test_a_renamed_file(self) -> None:
        self.assertIn("changeType", snapshot.FILE_FIELDS)
        file = {"path": "dist/a.js", "additions": 0, "deletions": 0}
        for kind, renamed in (("MODIFIED", False), ("DELETED", False), ("RENAMED", True), ("COPIED", True)):
            pr = self.parse(files={"totalCount": 2, "nodes": [{**file, "changeType": kind}, {**file, "changeType": "ADDED"}]})
            self.assertEqual((pr.renamed, len(pr.files)), (renamed, 2))

    def test_check_runs_that_name_no_time(self) -> None:
        def run(commit: str, status: str, started: datetime | None) -> Run:
            return Run(commit, status, "", "", "", "", started, None, id=len(status))
        runs = [run(HEAD, "QUEUED", None), run(OLD, "QUEUED", None), run(HEAD, "IN_PROGRESS", NOW), run(HEAD, "COMPLETED", None)]
        self.assertEqual((bots.run_ids(runs, HEAD), bots.run_ids(runs, OLD), bots.run_ids(runs, MAIN)), ([6, 9, 11], [6], []))
        suite = {"nodes": [{"checkRuns": {"nodes": [{**CR_DONE, "databaseId": 160450352504}, CR_DONE]}}]}
        self.assertEqual([r.id for r in snapshot.parse_runs(HEAD, suite)], [160450352504, 0])
        self.assertIn("databaseId name", snapshot.PR_FRAGMENT)
        self.assertIn("databaseId name", router.STILL)
        self.assertIn("headRefOid baseRefName", router.STILL)

    def test_check_states(self) -> None:
        def run(status: str, conclusion: str | None) -> dict[str, Any]:
            return {"__typename": "CheckRun", "name": "x", "status": status, "conclusion": conclusion, "startedAt": None, "checkSuite": {"app": {"databaseId": 1}}}
        cases = [("IN_PROGRESS", None, "running"), ("QUEUED", None, "running"), ("COMPLETED", "SUCCESS", "ok"), ("COMPLETED", "SKIPPED", "ok"),
                 ("COMPLETED", "NEUTRAL", "ok"), ("COMPLETED", "CANCELLED", "failed"), ("COMPLETED", "FAILURE", "failed"), ("COMPLETED", None, "failed")]
        self.assertEqual([c.state for c in snapshot.parse_checks(run(s, c) for s, c, _ in cases)], [x for _, _, x in cases])
        marks = [{"__typename": "StatusContext", "context": "x", "state": s, "createdAt": None} for s in ("SUCCESS", "PENDING", "EXPECTED", "ERROR", "FAILURE")]
        self.assertEqual([(c.app, c.state) for c in snapshot.parse_checks(marks)],
                         [(None, x) for x in ("ok", "running", "running", "failed", "failed")])

    def origins(self, node: dict[str, Any], history: list[dict[str, Any]] | None = None) -> list[int]:
        """The pull requests that count, of all commits. Fails when the history is asked for without need."""
        def asked(sha: str, page: int) -> list[dict[str, Any]]:
            self.assertIsNotNone(history, sha)
            return history or []
        return [n for o in snapshot.parse_origins(node, node["headRefOid"], ME, asked) for n in o.reviewed_in]

    def test_where_a_releases_commits_came_from(self) -> None:
        for name in ("district-core-swift-149", "worldinmotion-396"):  # merged before there was a bot-review
            node = RELEASES[name]
            self.assertEqual(len(snapshot.parse_origins(node, node["headRefOid"], ME, lambda sha, page: [])), node["commits"]["totalCount"])
            self.assertEqual(self.origins(node), [])
        node = copy.deepcopy(RELEASES["worldinmotion-396"])
        for c in node["commits"]["nodes"]:
            for p in c["commit"]["associatedPullRequests"]["nodes"]:
                passed_before_the_merge(p)
        # Eleven of its fifteen commits were never on a pull request of their own.
        self.assertEqual(self.origins(node), [397, 399, 400, 402])
        self.assertEqual(snapshot.parse_origins(node, OLD, ME, lambda sha, page: []), [])

        def last(of: dict[str, Any]) -> dict[str, Any]:
            return of["commits"]["nodes"][-1]["commit"]["associatedPullRequests"]["nodes"][0]

        def mark(of: dict[str, Any]) -> dict[str, Any]:
            return last(of)["commits"]["nodes"][0]["commit"]["status"]["context"]
        for change in ({"merged": False}, {"mergeCommit": None}, {"mergeCommit": {"oid": OLD}}, {"headRefOid": OLD}, {"mergedAt": None},
                       {"baseRefName": "release/9"}, {"number": 403}):
            changed = copy.deepcopy(node)
            last(changed).update(change)
            self.assertEqual(self.origins(changed), [397, 399, 400], change)
        url = "https://example.test/run#"
        for change, counts in (({"creator": {"login": "someone"}}, False), ({"creator": None}, False), ({"createdAt": None}, False), ({"createdAt": MERGED}, True),
                               ({"state": "PENDING"}, False), ({"targetUrl": None}, False), ({"targetUrl": "402@main"}, False), ({"targetUrl": url + "401@main"}, False),
                               ({"targetUrl": url + "402@release/9"}, False), ({"targetUrl": url + "1402@main,402@mainly"}, False), ({"targetUrl": url + "401@main,402@main"}, True)):
            changed = copy.deepcopy(node)
            mark(changed).update(change)
            self.assertEqual(self.origins(changed), [397, 399, 400] + [402] * counts, change)
        node["commits"]["totalCount"] = 101
        self.assertEqual(self.origins(node), [])

    def test_what_the_status_was_at_the_merge(self) -> None:
        """Another pull request with the same head changes the one status they share."""
        node = copy.deepcopy(RELEASES["worldinmotion-396"])
        p = node["commits"]["nodes"][-1]["commit"]["associatedPullRequests"]["nodes"][0]
        passed_before_the_merge(p)
        p["commits"]["nodes"][0]["commit"]["status"]["context"].update(createdAt="2026-12-20T10:00:01Z", targetUrl="https://example.test/run#403@release/9")

        def entry(id: int, at: str, **over: Any) -> dict[str, Any]:
            return {"id": id, "context": "bot-review", "state": "success", "created_at": at, "creator": {"login": ME},
                    "target_url": "https://example.test/run#402@main", **over}
        later, good = entry(9, "2026-12-20T10:00:01Z"), entry(5, BEFORE_MERGE)
        for history, counts in (([later, good], True), ([good, later], True), ([later], False), ([], False), ([later, entry(5, MERGED)], True),
                                ([entry(6, "2026-12-20T09:30:00Z", state="pending"), good], False), ([entry(4, "2026-12-20T08:30:00Z", state="pending"), good], True),
                                ([entry(6, BEFORE_MERGE, state="failure"), good], False), ([good, entry(6, BEFORE_MERGE, state="failure")], False), ([good, entry(4, BEFORE_MERGE, state="failure")], True),
                                ([entry(6, "2026-12-20T09:30:00Z", context="test", state="failure"), good], True), ([entry(6, BEFORE_MERGE, context="test")], False), ([{**good, "creator": {"login": "someone"}}], False),
                                ([{**good, "target_url": "https://example.test/run#401@main"}], False), ([{**good, "target_url": None}], False)):
            self.assertEqual(self.origins(node, history), [402] * counts, history)

    def test_the_names_on_a_success(self) -> None:
        self.assertEqual(snapshot.stamp([(12, "release/9.2"), (7, "main")]), "7@main,12@release/9.2")
        self.assertEqual(snapshot.stamp([(1, "a,2@main#x")]), "1@a%2C2%40main%23x")  # one name, whatever the branch is called

    def test_who_signed(self) -> None:
        commits = copy.deepcopy(PULLS["district-android-253"]["commits"])
        for signature, signed in (({"isValid": True, "wasSignedByGitHub": True}, True), ({"isValid": True, "wasSignedByGitHub": False}, False),
                                  ({"isValid": False, "wasSignedByGitHub": True}, False), (None, False)):
            commits["nodes"][-1]["commit"]["signature"] = signature
            self.assertIs(self.parse(commits=commits).commits[-1].signed, signed)

    def test_a_new_base_branch_starts_the_clock_again(self) -> None:
        moved = {"__typename": "BaseRefChangedEvent", "createdAt": "2026-12-26T01:00:00Z"}
        self.assertEqual(self.parse(timelineItems={"nodes": [moved]}).pushed.isoformat(), "2026-12-26T01:00:00+00:00")

    def test_deleted_accounts(self) -> None:
        pr = self.parse(author=None, comments={"nodes": [{"databaseId": 1, "author": None, "createdAt": "2026-12-25T10:00:00Z", "body": "@codex review"},
                                                         {"databaseId": 2, "author": None, "createdAt": None, "body": ""}]})
        self.assertEqual((pr.author, pr.author_bot, [c.author for c in pr.comments]), ("ghost", False, ["ghost"]))
        self.assertEqual(bots.read(BOTS["codex"], pr, ME, NOW).asked, [])

    def test_more_commits_than_were_read(self) -> None:
        commits = copy.deepcopy(PULLS["district-android-253"]["commits"])
        for more, complete in ((0, True), (1, False)):
            self.assertEqual(self.parse(commits={**commits, "totalCount": len(commits["nodes"]) + more}).all_commits, complete)

    def test_code_owners(self) -> None:
        self.assertEqual(snapshot.code_owners("# @no\n* @Sean @org/team x@example.com # @nor\n@path @b\n"), ["b", "sean"])

    def test_a_repository(self) -> None:
        api = FakeApi()
        api.add("app", 1)
        node = api.repos["app"]
        node["defaultBranchRef"]["rules"]["nodes"].append({"type": "REQUIRED_STATUS_CHECKS", "parameters": {"requiredStatusChecks": [
            {"context": "test", "integrationId": 15368}, {"context": "bot-review", "integrationId": None}]}})
        run = {**CUBIC_LIMITED, "status": "COMPLETED"}
        node["closed"]["nodes"] = [
            {"number": n, "updatedAt": ago(m).isoformat(), "commits": {"nodes": [{"commit": {"oid": OLD, "cubic": {"nodes": [{"checkRuns": {"nodes": [run]}}]}}}]}}
            for n, m in ((5, 60), (6, 200))]
        repo = snapshot.parse_repo(node, CODERABBIT_LISTS, NOW)
        self.assertEqual(repo.required, [("bot-review", None), ("test", 15368)])
        self.assertEqual((repo.closed, len(repo.old_cubic_runs)), ({5: ago(60)}, 2))
        self.assertEqual((repo.heads, repo.changed, repo.queued), ({1: "f" * 40}, {1: NOW}, set()))


class IgnoredFiles(unittest.TestCase):
    def test_lists(self) -> None:
        self.assertEqual(ignored.yaml_list(CODERABBIT_LISTS, "reviews", "path_filters"), ["!**/*.lock", "!**/generated/**"])
        self.assertEqual(len(ignored.yaml_list(CUBIC_LISTS, "reviews", "ignore", "files")), 3)
        for text in ("", "reviews:\n", "other:\n  path_filters:\n    - x\n", "reviews: {}\npath_filters:\n  - x\n"):
            self.assertEqual(ignored.yaml_list(text, "reviews", "path_filters"), [], text)

    def test_patterns(self) -> None:
        rules = ignored.Rules(["**/*.lock", "po/", "**/*Tests/**", "go.sum", "a/*.p?", "**/x/**"])
        for path in ("a.lock", "x/y/a.lock", "po/fr/a.po", "App/UnitTests/A.swift", "go.sum", "a/b.py", "x/a"):
            self.assertTrue(rules.skips(path), path)
        for path in ("a.lock.txt", "sub/po/a", "sub/go.sum", "a/b/c.py", ".github/a.lock", "a/.p", "ax/b"):
            self.assertFalse(rules.skips(path), path)

    def test_a_repositorys_own_file(self) -> None:
        own = "inheritance: true\nreviews:\n  path_filters:\n    - \"!po/**\"\n"
        rules = ignored.coderabbit_rules(CODERABBIT_LISTS, own)
        self.assertTrue(rules.skips("po/a") and rules.skips("Cargo.lock"))
        rules = ignored.coderabbit_rules(CODERABBIT_LISTS, own.replace("inheritance: true\n", ""))
        self.assertTrue(rules.skips("po/a") and not rules.skips("Cargo.lock"))
        self.assertFalse(ignored.coderabbit_rules(CODERABBIT_LISTS, own.replace("!po", "po")).skips("Cargo.lock"))


# --- a whole pass, against a GitHub made of dictionaries -------------------------------------


class FakeApi:
    """Answers the router's queries from fixtures; keeps what is written."""

    def __init__(self) -> None:
        self.repos: dict[str, dict[str, Any]] = {}
        self.pulls: dict[tuple[str, int], dict[str, Any]] = {}
        self.compare: dict[str, dict[str, Any]] = {}
        self.compared: dict[str, dict[str, Any]] = {}  # by both ends
        self.writes: list[tuple[str, str, dict[str, Any]]] = []
        self.fail: str = ""
        self.pages: dict[str, Any] = {}
        self.origins: dict[tuple[str, int], dict[str, Any]] = {}
        self.ends: str | Exception = ""
        self.more: list[dict[str, Any]] = []  # further pages of open pull requests
        self.editors: dict[str, Any] = {}
        self.queries: list[str] = []
        self.now: dict[str, Any] = {}  # what the last look finds changed
        self.history: dict[str, list[dict[str, Any]]] = {}  # statuses by commit
        self.shown: dict[str, Any] = {}  # and the newest of each context, or the error it gives

    def add(self, name: str, *numbers: int, queue: list[dict[str, Any]] | None = None) -> None:
        self.repos[name] = {
            "nameWithOwner": f"org/{name}",
            "defaultBranchRef": {"name": "main", "rules": {"nodes": [{"type": "MERGE_QUEUE", "parameters": None}]}},
            "owners": {"text": f"# x\n* @{OWNER} @org/team\n"}, "coderabbit": None, "mergeQueue": {"entries": {"nodes": queue or []}},
            "open": {"pageInfo": {"hasNextPage": False}, "nodes": [
                {"number": n, "isDraft": False, "baseRefName": "main", "headRefOid": self.pulls.get((name, n), {}).get("headRefOid", "f" * 40)} for n in numbers]},
            "closed": {"nodes": []}}

    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        self.queries.append(query)
        if variables and "userContentEdits" in query:
            return {"rateLimit": {"cost": 1}, "node": self.editors}
        if variables and "associatedPullRequests" in query:
            return {"rateLimit": {"cost": 2}, "repository": {"pullRequest": self.origins[(variables["name"], variables["number"])]}}
        if variables:
            node = self.pulls[(variables["name"], variables["number"])]
            return {"repository": {"pullRequest": {"state": "OPEN", "isDraft": False, "headRefOid": node["headRefOid"], "baseRefName": node["baseRefName"],
                                                    "comments": node["comments"],
                                                    "commits": {"nodes": [c for c in node["commits"]["nodes"] if c["commit"]["oid"] == node["headRefOid"]]}, **self.now}}}
        out: dict[str, Any] = {"rateLimit": {"cost": 1, "remaining": 100}}
        if '"cubic-config"' in query:
            return {**out, "a": {"object": {"text": CODERABBIT_LISTS}}, "b": {"object": {"text": CUBIC_LISTS}}, "c": {"object": {"text": "* @fallback"}}}
        if "node(id:" in query:
            return {**out, "node": self.pages}
        if ") { pullRequests(" in query:
            return {**out, "repository": {"pullRequests": self.more.pop(0)}}
        for alias, name, number in re.findall(r'(k\d+): repository\(owner: "org", name: "([^"]+)"\) \{ (?:pullRequest\(number: (\d+)\))?', query):
            if self.fail and self.fail == f"{name}{number}":
                raise ApiError("POST /graphql: HTTP 502")
            found = {"pullRequest": self.pulls[(name, int(number))]} if number else self.repos[name]
            out[alias] = copy.deepcopy(found)
        return out

    def get(self, path: str) -> Any:
        if found := re.fullmatch(r"/repos/org/app/commits/(\w{40})/statuses\?per_page=100&page=1", path):
            return self.history.get(found[1])
        if found := re.fullmatch(r"/repos/org/app/commits/(\w{40})/status\?per_page=100", path):
            if isinstance(there := self.shown.get(found[1]), Exception):
                raise there
            return {"statuses": there or []}
        if (exact := path.split("/compare/")[-1].split("?")[0]) in self.compared:
            return self.compared[exact]
        return self.compare[re.search(r"\.\.\.(\w+)", path)[1]]  # type: ignore[index]

    def post(self, path: str, body: dict[str, Any]) -> Any:
        self.writes.append(("POST", path, body))
        return {"id": 999}

    def patch(self, path: str, body: dict[str, Any]) -> Any:
        self.writes.append(("PATCH", path, body))

    def expires(self, path: str) -> str:
        if isinstance(self.ends, Exception):
            raise self.ends
        return self.ends


def comment_node(id: int, login: str, body: str, at: datetime, kind: str = "User") -> dict[str, Any]:
    return {"databaseId": id, "author": {"__typename": kind, "login": login}, "authorAssociation": "MEMBER", "editor": None,
            "createdAt": at.isoformat(), "lastEditedAt": None, "body": body}


class FakeGit(merges.Merges):
    def __init__(self) -> None:
        super().__init__("")
        self.answers: dict[str, list[str] | None] = {}
        self.failures = self.closed = 0

    def close(self) -> None:
        self.closed += 1

    def changed(self, repo: str, commit: str) -> list[str]:
        if self.failures:
            self.failures -= 1
            raise merges.Unknown("git exit status 128")
        if (found := self.answers.get(commit)) is None:
            raise merges.Unknown("git `x`")
        return found


class Whole(unittest.TestCase):
    def setUp(self) -> None:
        self.git = FakeGit()
        self.api = self.reads = FakeApi()
        self.lines: list[str] = []
        self.run_number = 0
        self.settings: dict[str, str] = {"OWNER": "org"}
        self.names = ["app"]
        self.api.add(".github")
        # District Android 253, before anything was asked: its head is green and unread.
        node = copy.deepcopy(PULLS["district-android-253"])
        node["comments"]["nodes"] = []
        for c in node["commits"]["nodes"]:
            c["commit"]["coderabbit"]["nodes"] = c["commit"]["cubic"]["nodes"] = []
        node["reviews"]["nodes"] = []
        self.node = node
        self.head = node["headRefOid"]
        self.api.pulls[("app", 253)] = node
        self.api.add("app", 253)

    def go(self, *names: str, live: str = "app", token: str = "true", **env: str) -> list[dict[str, Any]]:
        names = names or ("app",)
        config = router.Config.from_env({"OWNER": "org", "REVIEW_ROUTER_LIVE": live, "REVIEW_ROUTER_ACCOUNT": ME, "HAS_TOKEN": token, **env}, list(names))
        self.status, ops, self.summary = router.plan(self.api, config, list(names), self.git, self.run_number, self.lines.append, lambda: NOW)
        self.settings = {"OWNER": "org", "REVIEW_ROUTER_LIVE": live, "REVIEW_ROUTER_ACCOUNT": ME, "HAS_TOKEN": token, **env}
        self.names = list(names)
        self.no_fault_inside()
        return json.loads(json.dumps(ops))

    def no_fault_inside(self) -> None:
        """A fault in the router gives `pending` too, which a test must not take for its verdict."""
        self.assertEqual([x for x in self.lines if "could not be decided (" in x and "(ApiError" not in x], [])

    def act(self, ops: list[dict[str, Any]]) -> int:
        merges = [["app", commit, files] for commit, files in self.git.answers.items() if files is not None]
        failed = router.act(self.api, self.reads, {"env": self.settings, "repos": self.names, "ops": ops, "merges": merges},
                            "https://example.test/run", self.lines.append, lambda: NOW)
        self.no_fault_inside()
        return failed

    def test_log_only_by_default_and_without_a_token(self) -> None:
        for kw in ({"live": ""}, {"token": ""}, {"DRY_RUN": "true"}, {"live": "all", "token": "false"}):
            self.lines.clear()
            self.assertEqual(self.go(**kw), [], kw)
            self.assertEqual(self.status, 0)
            self.assertTrue(any(x.startswith("[log only] app#253") and "would post: @coderabbitai review" in x for x in self.lines), self.lines)
        self.assertIn("| app#253 | pending |", self.summary)

    def test_live_asks_writes_the_status_and_one_comment(self) -> None:
        self.assertEqual(self.act(self.go()), 0)
        ask, status, comment = self.api.writes
        self.assertEqual(ask, ("POST", "/repos/org/app/issues/253/comments", {"body": "@coderabbitai review"}))
        self.assertEqual(status[1], f"/repos/org/app/statuses/{self.head}")
        self.assertEqual((status[2]["state"], status[2]["context"]), ("pending", "bot-review"))
        self.assertIn('{"asked":[{"bot":"coderabbit","head":"' + self.head + '","id":999}]', comment[2]["body"])
        # Its own comment must never be a request itself.
        for bot in BOTS.values():
            self.assertNotIn("@", comment[2]["body"])
            self.assertFalse(bot.asked_in(comment[2]["body"]))

    def test_a_request_on_a_pull_request_into_a_release_branch(self) -> None:
        self.node["baseRefName"] = "release/9.2"
        self.assertEqual(self.act(self.go()), 0)
        self.assertEqual(self.api.writes[0], ("POST", "/repos/org/app/issues/253/comments", {"body": "@coderabbitai review"}))

    def test_the_next_pass_waits_and_writes_nothing_twice(self) -> None:
        self.act(self.go())
        nodes = self.node["comments"]["nodes"]
        nodes += [comment_node(999, ME, "@coderabbitai review", NOW), comment_node(1000, ME, self.api.writes[2][2]["body"], NOW)]
        self.node["head"]["nodes"][0]["commit"]["status"] = {"context": {"state": "PENDING", "description": self.api.writes[1][2]["description"]}}
        ops = self.go()
        self.assertEqual([(o["status"], o["ask"], o["comment"]) for o in ops], [(None, None, None)])
        self.assertFalse(any("not there" in x for x in self.lines))

    def test_a_marker_never_makes_a_verdict(self) -> None:
        fake = json.dumps({"asked": [{"bot": "coderabbit", "id": 5, "head": self.head}, {"bot": "x"}, 7], "head": self.head, "state": "success",
                           "read": self.head})
        self.node["comments"]["nodes"] = [comment_node(6, ME, f"<!-- review-router:v1 {fake} -->\nreviewed", NOW - timedelta(minutes=2))]
        ops = self.go()
        self.assertEqual(ops[0]["status"][0], "pending")
        self.assertEqual(ops[0]["ask"]["body"], "@coderabbitai review")
        self.assertEqual(ops[0]["comment"]["asked"], [])
        self.assertTrue(any("lists a request to coderabbit that is not there" in x for x in self.lines))
        # Nor is a comment that is there, and is no request.
        self.node["comments"]["nodes"].append(comment_node(5, ME, "thanks", NOW - timedelta(minutes=2)))
        self.assertEqual(self.go()[0]["comment"]["asked"], [])
        self.act(ops)
        self.assertEqual(self.api.writes[-1][0:2], ("PATCH", "/repos/org/app/issues/comments/6"))

    def test_a_marker_that_is_not_the_routers(self) -> None:
        for body, login in (("<!-- review-router:v1 {} -->", "stranger"), ("<!-- review-router:v1 {broken} -->", ME)):
            self.node["comments"]["nodes"] = [comment_node(6, login, body, NOW)]
            self.assertEqual(self.go()[0]["comment"]["id"], 6 if login == ME else 0)

    def only_pending(self, why: str) -> None:
        """No request and no comment; the status, so that an earlier success does not stay."""
        (write,) = self.api.writes
        self.assertEqual((write[:2], write[2]["state"]), (("POST", f"/repos/org/app/statuses/{self.head}"), "pending"))
        self.assertTrue(write[2]["description"].startswith("No request posted: "), write)
        self.assertIn(why, write[2]["description"])
        self.assertLessEqual(len(write[2]["description"]), 140)
        self.api.writes.clear()

    def test_overtaken_between_the_two_steps(self) -> None:
        # An override gave the success that is there; it was taken back before this run.
        self.node["head"]["nodes"][0]["commit"]["status"] = {"context": {"state": "SUCCESS", "description": "Override"}}
        ops = self.go()
        self.node["comments"]["nodes"] = [comment_node(50, ME, "@codex review", NOW)]
        self.assertEqual(self.act(ops), 0)
        self.only_pending("somebody else just asked")
        self.node["headRefOid"] = "e" * 40
        self.node["comments"]["nodes"] = []
        self.act(ops)
        self.only_pending("")
        self.node["headRefOid"] = self.head
        for changed in ({"isDraft": True}, {"state": "CLOSED"}, {"baseRefName": "release/9.2"}):
            self.api.now = changed
            self.act(ops)
            self.only_pending("it changed since")
        self.api.now = {}
        passer_by = {**comment_node(53, "stranger", "@codex review", NOW), "authorAssociation": "NONE"}
        self.node["comments"]["nodes"] = [passer_by, comment_node(51, "some-app", "@codex review", NOW, "Bot"), comment_node(52, ME, "thanks", NOW)]
        self.act(ops)
        self.assertEqual(len(self.api.writes), 3)

    def test_a_bot_that_began_or_answered_since_the_plan(self) -> None:
        def suite(start: str, end: str | None) -> dict[str, Any]:
            return {"nodes": [{"checkRuns": {"nodes": [{**CR_DONE, "status": "COMPLETED" if end else "IN_PROGRESS", "startedAt": start, "completedAt": end}]}}]}
        head = next(c["commit"] for c in self.node["commits"]["nodes"] if c["commit"]["oid"] == self.head)
        # A check run from long ago that never ended is known, and holds nothing back.
        head["cubic"] = suite("2026-12-26T10:00:00Z", None)
        ops = self.go()
        self.assertEqual(ops[0]["ask"]["body"], "@coderabbitai review")
        for app, new in (("coderabbit", suite("2026-12-26T12:01:00Z", None)), ("coderabbit", suite("2026-12-26T11:59:00Z", "2026-12-26T12:01:00Z")),
                         ("cubic", suite("2026-12-26T10:00:00Z", "2026-12-26T12:01:00Z"))):
            before, head[app] = head[app], new
            self.assertEqual(self.act(ops), 0)
            self.only_pending("was active since the plan")
            head[app] = before
        self.node["comments"]["nodes"] = [comment_node(51, CODEX, "<!-- x -->", NOW, "Bot")]  # Codex has no check run
        self.act(ops)
        self.only_pending("Codex was active")
        self.node["comments"]["nodes"] = []
        self.act(ops)
        self.assertEqual(len(self.api.writes), 3)

    def test_a_check_run_that_waits_without_a_time(self) -> None:
        def waiting(ids: list[int]) -> dict[str, Any]:
            return {"nodes": [{"checkRuns": {"nodes": [{**CR_DONE, "databaseId": i, "status": "QUEUED", "conclusion": None, "startedAt": None, "completedAt": None} for i in ids]}}]}
        head = next(c["commit"] for c in self.node["commits"]["nodes"] if c["commit"]["oid"] == self.head)
        for app in ("cubic", "coderabbit"):
            for known, now, writes in (([], [5], 1), ([5], [5, 6], 1), ([5], [6], 1), ([5], [5], 3), ([5], [], 3)):  # one: the pending status
                head[app] = waiting(known)
                ops = self.go()
                self.assertTrue(ops[0]["ask"], (app, known))
                head[app] = waiting(now)
                self.api.writes.clear()
                self.act(ops)
                self.assertEqual(len(self.api.writes), writes, (app, known, now))
            head[app] = {"nodes": []}

    def states(self) -> list[tuple[str, str]]:
        """The commit statuses that were written, in order."""
        return [(path.split("/")[-1][:7], body["state"]) for _, path, body in self.api.writes if "/statuses/" in path]

    def test_a_success_is_written_as_a_second_look_finds_it(self) -> None:
        self.node["reviews"] = {"nodes": [self.override(OWNER)]}
        ops = self.go()
        self.assertEqual(ops[0]["status"][0], "success")
        self.assertEqual((self.act(ops), self.states()), (0, [(self.head[:7], "success")]))
        self.assertFalse(any("no success written" in x for x in self.lines))
        moved = {"__typename": "BaseRefChangedEvent", "createdAt": (NOW + timedelta(minutes=1)).isoformat()}
        for change in ({"reviews": {"nodes": [self.override(OWNER, body="taken back")]}}, {"reviews": {"nodes": [self.override(OWNER, state="DISMISSED")]}},
                       {"reviews": {"nodes": [self.override(OWNER, lastEditedAt=NOW.isoformat())]}},
                       {"timelineItems": {"nodes": [*self.node["timelineItems"]["nodes"], moved]}}):
            before = {k: self.node[k] for k in change}
            self.node.update(change)
            self.api.writes.clear()
            self.assertEqual((self.act(ops), self.states()), (0, [(self.head[:7], "pending")]), change)
            self.assertTrue(all("/statuses/" in path for _, path, _ in self.api.writes))  # and nobody is asked
            self.assertIn("no success written: the second look did not find one", "\n".join(self.lines))
            self.node.update(before)

    def test_no_success_for_what_changed_or_is_gone(self) -> None:
        self.node["reviews"] = {"nodes": [self.override(OWNER)]}
        ops = self.go()
        self.api.add("app")  # merged or closed
        self.assertEqual((self.act(ops), self.api.writes), (0, []))
        self.api.add("app", 253)
        self.node.update(self.another(253))  # a push
        self.act(ops)
        self.assertEqual(self.api.writes, [])

    def test_what_cannot_be_read_again_is_pending(self) -> None:
        self.node["reviews"] = {"nodes": [self.override(OWNER)]}
        self.node["head"]["nodes"][0]["commit"]["status"] = {"context": {"state": "SUCCESS", "description": "an older reason"}}
        ops = self.go()
        for fail in ("app253", "app", "everything"):
            self.api.fail = fail
            self.api.writes.clear()
            with mock.patch.object(self.api, "graphql", side_effect=ApiError("HTTP 502")) if fail == "everything" else contextlib.nullcontext():
                self.assertEqual(self.act(ops), 1, fail)
            self.assertEqual([(path.split("/")[-1], body["state"], body["description"]) for _, path, body in self.api.writes],
                             [(self.head, "pending", "Could not be read: the next run decides")], fail)
        self.api.fail = "app7"
        self.queued(7)
        self.api.add("app", 7, queue=[self.entry(1, 7, "1" * 40, f"{7:040x}")])
        self.api.writes.clear()
        self.assertEqual(self.act([{**ops[0], "kind": "group", "number": 7, "head": "1" * 40}]), 1)
        self.assertEqual(self.states(), [("1" * 7, "pending")])

    def test_each_success_gets_its_own_second_look(self) -> None:
        nodes = [{**self.another(n), "reviews": {"nodes": [self.override(OWNER, commit={"oid": f"{n:040x}"})]}} for n in (7, 8)]
        self.api.pulls.update({("app", n["number"]): n for n in nodes})
        self.api.add("app", 7, 8)
        ops = self.go()
        self.assertEqual([o["status"][0] for o in ops], ["success", "success"])
        real = self.api.post

        def post(path: str, body: dict[str, Any]) -> Any:
            nodes[1]["reviews"] = {"nodes": []}  # taken back while the first one is written
            return real(path, body)
        with mock.patch.object(self.api, "post", post):
            self.assertEqual(self.act(ops), 0)
        self.assertEqual(self.states(), [(f"{7:040x}"[:7], "success"), (f"{8:040x}"[:7], "pending")])

    def test_second_looks_end_in_time_and_groups_go_first(self) -> None:
        self.queued(7, 8)
        self.api.add("app", 7, 8, queue=[self.entry(1, 7, "1" * 40, f"{7:040x}"), self.entry(2, 8, "2" * 40, f"{8:040x}")])
        ops = self.go()
        self.assertEqual([o["kind"] for o in ops], ["pull", "pull", "group", "group"])
        clock = [NOW]
        real = self.api.post

        def post(path: str, body: dict[str, Any]) -> Any:
            clock[0] += timedelta(seconds=50)
            return real(path, body)
        made = {"env": self.settings, "repos": self.names, "ops": ops, "merges": []}
        with mock.patch.object(self.api, "post", post):
            self.assertEqual(router.act(self.api, self.reads, made, "", self.lines.append, lambda: clock[0]), 0)
        self.assertEqual(self.states(), [("1" * 7, "success"), ("2" * 7, "success"), (f"{7:040x}"[:7], "success")])
        self.assertIn("1 successes wait for the next run: no time for more second looks", self.lines)

    def test_a_group_is_looked_at_up_to_its_own_place(self) -> None:
        self.queued(7, 8)
        self.api.add("app", 7, 8, queue=[self.entry(1, 7, "1" * 40, f"{7:040x}"), self.entry(2, 8, "2" * 40, f"{8:040x}")])
        ops = [o for o in self.go() if o["kind"] == "group"]
        self.api.fail = "app8"
        self.assertEqual((self.act(ops[:1]), self.states()), (0, [("1" * 7, "success")]))

    def test_a_success_names_what_it_is_for(self) -> None:
        self.node["reviews"] = {"nodes": [self.override(OWNER)]}

        def link() -> str:
            self.api.writes.clear()
            self.act(self.go())
            return self.api.writes[0][2]["target_url"]
        self.assertEqual(link(), "https://example.test/run#253@main")
        mark = {"state": "SUCCESS", "description": self.api.writes[0][2]["description"], "targetUrl": "https://example.test/older-run#253@main"}
        head = self.node["head"]["nodes"][0]["commit"]
        head["status"] = {"context": mark}
        self.assertEqual([o["status"] for o in self.go()], [None])  # it says so already
        for names in ("253@release/9", "254@main", "253@main,254@main", ""):
            mark["targetUrl"] = f"https://example.test/older-run#{names}"
            self.assertEqual(link(), "https://example.test/run#253@main", names)
        del head["status"]
        self.two_on_one_head()
        self.assertEqual(link(), "https://example.test/run#253@main,254@main")
        self.node["reviews"] = {"nodes": []}
        for o in self.go():
            self.assertFalse(o.get("for"))
        self.act([{**self.go()[0], "for": "253@main"}])
        self.assertEqual({b["target_url"] for _, p, b in self.api.writes if b.get("state") == "pending"}, {"https://example.test/run"})

    def test_another_one_with_the_same_head_since_the_plan(self) -> None:
        self.node["reviews"] = {"nodes": [self.override(OWNER)]}
        ops = self.go()
        other = self.two_on_one_head()
        other["reviews"] = {"nodes": []}
        next(c["commit"] for c in other["commits"]["nodes"] if c["commit"]["oid"] == self.head)["coderabbit"] = {"nodes": []}
        self.act(ops)
        self.assertEqual(self.states(), [(self.head[:7], "pending")])
        self.assertRegex(self.api.writes[0][2]["description"], "^#254, with the same commit: A second look was not sure")

    def test_recheck_follows_the_commit_when_the_first_pr_closes(self) -> None:
        self.node["reviews"] = {"nodes": [self.override(OWNER)]}
        other = self.two_on_one_head()
        ops = self.go()
        self.api.add("app", 254)
        other["reviews"] = {"nodes": []}
        for item in other["commits"]["nodes"]:
            item["commit"]["coderabbit"] = {"nodes": []}
        self.act(ops)
        self.assertEqual(self.states(), [(self.head[:7], "pending")])
        self.api.writes.clear()
        self.api.fail = "app254"  # the one that is left cannot be read
        self.assertEqual(self.act(ops), 1)
        self.assertEqual([body["description"] for _, _, body in self.api.writes], ["Could not be read: the next run decides"])

    def test_an_unbuilt_predecessor_holds_the_group(self) -> None:
        self.queued(8, more=(7,))
        earlier = {**self.entry(1, 7, "1" * 40), "headCommit": None}
        built = self.entry(2, 8, "2" * 40, f"{8:040x}")
        last = {"position": 3, "headCommit": None, "pullRequest": None}
        for queue in ([earlier, built], [earlier, built, last], [last, built, earlier]):
            self.api.add("app", 7, 8, queue=queue)
            self.assertEqual(self.groups(), [(8, "pending", "No bot review yet of an unread queue entry")])
        self.api.add("app", 7, 8, queue=[built, last])  # one behind it holds nothing back
        self.assertEqual(self.groups()[0][1], "success")

    def test_the_second_look_writes_no_comment_twice(self) -> None:
        self.node["reviews"] = {"nodes": [self.override(OWNER)]}
        self.node["comments"]["nodes"] = [comment_node(6, ME, "<!-- review-router:v1 {} -->\nold", NOW)]
        self.two_on_one_head()["comments"]["nodes"][0]["databaseId"] = 7
        self.act(self.go())
        self.assertEqual(sorted(path.split("/")[-1] for how, path, _ in self.api.writes if how == "PATCH"), ["6", "7"])
        self.assertEqual(self.states(), [(self.head[:7], "success")])

    def test_the_successes_come_last(self) -> None:
        self.node["reviews"] = {"nodes": [self.override(OWNER)]}
        self.api.pulls[("app", 254)] = {**self.another(254), "reviews": {"nodes": []}}
        self.api.add("app", 253, 254)
        ops = self.go()
        self.assertEqual([o["status"][0] for o in ops], ["success", "pending"])
        self.reads, self.api = self.api, FakeApi()
        self.act(ops)
        self.assertEqual(self.states(), [(f"{254:040x}"[:7], "pending"), (self.head[:7], "success")])
        self.assertEqual((self.api.queries, self.reads.writes), ([], []))  # one token writes, the other reads
        asked = next(i for i, q in enumerate(self.reads.queries) if "state isDraft" in q)
        self.assertIn('"cubic-config"', self.reads.queries[asked + 1])  # read again after the other writes

    def test_a_merge_group_is_looked_at_again(self) -> None:
        self.queued(7, 8)
        self.api.add("app", 7, 8, queue=[self.entry(1, 7, "1" * 40, f"{7:040x}"), self.entry(2, 8, "2" * 40, f"{8:040x}")])
        ops = [o for o in self.go() if o["kind"] == "group"]
        self.act(ops)
        self.act(ops[1:])
        self.assertEqual(self.states(), [("1" * 7, "success"), ("2" * 7, "success"), ("2" * 7, "success")])
        self.api.writes.clear()
        self.api.pulls[("app", 7)]["reviews"]["nodes"][0]["state"] = "DISMISSED"
        self.act(ops[1:])  # the one ahead of it counts
        self.assertEqual(self.states(), [("2" * 7, "pending")])
        self.api.writes.clear()
        self.api.add("app", 7, 8)  # the queue was built anew
        self.act(ops)
        self.assertEqual(self.api.writes, [])

    def test_a_new_version_of_our_text_check_on_the_second_look(self) -> None:
        self.bump(self.PIN + "1" * 40, self.PIN + "2" * 40)
        self.act(self.go("app", ".github"))
        self.assertEqual(self.states(), [(self.head[:7], "success")])

    def test_the_last_look_is_with_the_reading_token(self) -> None:
        ops = self.go()
        self.api = FakeApi()  # the one that writes
        self.act(ops)
        self.assertEqual((self.api.queries, len(self.api.writes), self.reads.writes), ([], 3, []))

    def test_a_write_that_fails_does_not_stop_the_rest(self) -> None:
        ops = self.go()
        good = {**ops[0], "ask": None, "comment": None}
        real = self.api.post

        def post(path: str, body: dict[str, Any]) -> Any:
            if path.endswith("/comments"):
                raise ApiError("POST: HTTP 403")
            return real(path, body)
        self.api.post = post  # type: ignore[method-assign]
        self.assertEqual(self.act([ops[0], good]), 1)
        self.assertEqual(self.api.writes.pop()[2]["description"], good["status"][1])
        self.only_pending("GitHub gave an error")
        with mock.patch.object(router, "_overtaken", side_effect=ApiError("GET: HTTP 502")):  # the last look itself
            self.assertEqual(self.act([ops[0]]), 1)
        self.only_pending("GitHub gave an error")
        self.assertEqual(self.act([{**ops[0], "status": None}]), 1)  # what is there says pending already
        self.assertEqual(self.api.writes, [])

    def test_one_bad_repository_or_pull_request(self) -> None:
        self.api.pulls[("two", 253)] = self.node
        self.api.add("two", 253)
        for fail in ("app", "app253"):
            self.api.fail, self.lines[:] = fail, []
            ops = self.go("app", "two", live="all")
            self.assertEqual((self.status, [o["status"][1] for o in ops if o["repo"] == "app"]), (1, [router.UNREAD] if fail == "app253" else []))
            self.assertEqual(len([o for o in ops if o["repo"] == "two"]), 1)
            self.assertTrue(any(x.startswith("::error::app") for x in self.lines))

    def runs(self, times: int) -> list[str]:
        """What so many runs in a row write on the head, when each sees what the last one left."""
        wrote = []
        for _ in range(times):
            self.act(self.go())
            for _, path, body in self.api.writes:
                if path.endswith(f"/statuses/{self.head}"):
                    wrote.append(body["description"])
                    status = {"state": body["state"], "context": body["context"], "description": body["description"]}
                    self.api.shown[self.head] = [{"state": "success", "context": "ci", "description": None}, status]
                    self.node["head"]["nodes"][0]["commit"]["status"] = {"context": {**status, "state": status["state"].upper()}}
            self.api.writes.clear()
        return wrote

    def test_a_lasting_fault_writes_its_status_once(self) -> None:
        # GitHub takes 1,000 statuses per commit, and a success has to fit in after the fault.
        self.api.fail = "app253"
        self.assertEqual(self.runs(3), [router.UNREAD])
        self.api.shown[self.head] = [{"state": "success", "context": "bot-review", "description": router.UNREAD}]
        self.assertEqual(self.runs(1), [router.UNREAD])  # an earlier success never stays
        self.api.shown[self.head] = ApiError("GET: HTTP 502")
        self.assertEqual(self.runs(1), [router.UNREAD])
        self.api.fail = ""
        post = self.api.post
        def locked(path: str, body: dict[str, Any]) -> Any:
            if path.endswith("/comments"):
                raise ApiError("POST: HTTP 403")
            return post(path, body)
        with mock.patch.object(self.api, "post", side_effect=locked):
            self.assertEqual(self.runs(3), ["No request posted: GitHub gave an error"])
        self.assertEqual(self.runs(1), ["Asked CodeRabbit at 12:00 UTC"])

    def another(self, number: int) -> dict[str, Any]:
        """A pull request like the first, with a head of its own."""
        node = {**copy.deepcopy(self.node), "number": number, "headRefOid": f"{number:040x}"}
        node["head"]["nodes"][0]["commit"]["oid"] = node["commits"]["nodes"][-1]["commit"]["oid"] = node["headRefOid"]
        return node

    def test_two_pull_requests_of_one_author_take_turns(self) -> None:
        self.api.pulls[("app", 254)] = self.another(254)
        self.api.add("app", 253, 254)
        self.api.pulls[("two", 1)] = {**copy.deepcopy(self.node), "number": 1}
        self.api.add("two", 1)
        ops = self.go("app", "two", live="all")
        self.assertEqual([bool(o["ask"]) for o in ops], [True, False, True])
        self.assertIn("Next in line for CodeRabbit, after app#253", ops[1]["status"][1])

    def test_coderabbit_is_asked_already_on_another_of_the_authors(self) -> None:
        for body, login, kind in (("@coderabbitai review", ME, "User"), (CR_IN_PROGRESS, CODERABBIT, "Bot")):
            other = self.another(254)
            other["comments"]["nodes"] = [comment_node(3, login, body, NOW - timedelta(minutes=2), kind)]
            self.api.pulls[("app", 254)] = other
            self.api.add("app", 253, 254)
            ops = self.go()
            self.assertEqual((ops[0]["ask"], ops[0]["status"][1]), (None, "Next in line for CodeRabbit, after app#254"))

    def test_a_silent_bot_is_not_asked_on_the_next_pull_request(self) -> None:
        other = {**copy.deepcopy(self.node), "number": 254}
        other["comments"]["nodes"] = [comment_node(3, ME, "@coderabbitai review", NOW - timedelta(minutes=20))]
        self.api.pulls[("app", 254)] = other
        self.api.add("app", 253, 254)
        self.assertEqual([o["ask"]["body"] for o in self.go()], ["@cubic-dev-ai review this PR"] * 2)

    def test_only_a_team_owns_the_code(self) -> None:
        self.api.repos["app"]["owners"] = {"text": "* @org/approvers"}
        self.node["reviews"] = {"nodes": [self.override("fallback")]}
        self.assertEqual(self.go()[0]["status"], ["success", f"Override: {OVERRIDE} in a review by fallback"])

    def override(self, login: str, **more: Any) -> dict[str, Any]:
        return {"id": "PRR_1", "author": {"__typename": "User", "login": login}, "state": "APPROVED", "submittedAt": NOW.isoformat(), "lastEditedAt": None,
                "body": OVERRIDE, "commit": {"oid": self.head}, **more}

    def test_an_edited_override(self) -> None:
        self.node["reviews"] = {"nodes": [self.override(OWNER, lastEditedAt=NOW.isoformat())]}
        for login, total, state in ((OWNER, 1, "success"), (ME, 1, "pending"), (OWNER, 101, "pending")):
            self.api.editors = {"userContentEdits": {"totalCount": total, "nodes": [{"editor": {"login": login}}]}}
            self.assertEqual(self.go()[0]["status"][0], state)
        self.api.editors = {}
        self.assertEqual(self.go()[0]["status"][0], "pending")

    def release(self) -> list[dict[str, Any]]:
        self.node["headRefName"], self.node["baseRefName"] = "release/9.2.2", "main"
        self.api.origins[("app", 253)] = node = copy.deepcopy(RELEASES["worldinmotion-396"])
        node["headRefOid"] = self.head
        node["commits"]["nodes"] = node["commits"]["nodes"][-2:]
        node["commits"]["totalCount"] = 2
        return node["commits"]["nodes"]

    def test_a_release_is_reviewed_unless_every_commit_was(self) -> None:
        commits = self.release()
        self.assertEqual((self.go()[0]["status"][0], self.go()[0]["ask"]["body"]), ("pending", "@coderabbitai review"))
        for c in commits:
            passed_before_the_merge(c["commit"]["associatedPullRequests"]["nodes"][0])
        self.assertEqual(self.go()[0]["status"], ["success", "Exempt: a release: each commit passed bot-review on its own pull request"])
        origin = commits[-1]["commit"]["associatedPullRequests"]["nodes"][0]
        origin["commits"]["nodes"][0]["commit"]["status"]["context"].update(createdAt="2026-12-21T10:00:00Z", state="PENDING")
        self.assertEqual(self.go()[0]["status"][0], "pending")
        self.api.history[origin["headRefOid"]] = [{"id": 1, "context": "bot-review", "state": "success", "created_at": BEFORE_MERGE, "creator": {"login": ME},
                                                   "target_url": f"https://example.test/run#{origin['number']}@main"}]
        self.assertEqual(self.go()[0]["status"][0], "success")
        self.assertIn("1 REST requests", self.lines[-1])
        self.assertIn("points", self.lines[-1])

    def test_release_evidence_on_the_next_status_page(self) -> None:
        commits = self.release()
        for item in commits:
            passed_before_the_merge(item["commit"]["associatedPullRequests"]["nodes"][0])
        origin = commits[-1]["commit"]["associatedPullRequests"]["nodes"][0]
        origin["commits"]["nodes"][0]["commit"]["status"]["context"].update(createdAt="2026-12-21T10:00:00Z")
        good = {"id": 1, "context": "bot-review", "state": "success", "created_at": BEFORE_MERGE,
                "creator": {"login": ME}, "target_url": f"https://example.test/run#{origin['number']}@main"}
        with mock.patch.object(self.api, "get", side_effect=[[{"context": "build"}] * 100, [good]]) as get:
            self.assertEqual(self.go()[0]["status"][0], "success")
            self.assertIn("page=2", get.call_args.args[0])
        with mock.patch.object(self.api, "get", side_effect=[[good] + [{"context": "build"}] * 99]) as get:
            self.assertEqual(self.go()[0]["status"][0], "success")  # found: no further page
            self.assertEqual(get.call_count, 1)

    def test_a_dependabot_branch_with_a_merge_of_its_own_code(self) -> None:
        node = copy.deepcopy(PULLS["district-core-swift-143"])
        merge = node["commits"]["nodes"][-1]["commit"]
        main = merge["parents"]["nodes"][1]["oid"]
        node["author"] = {"__typename": "Bot", "login": "dependabot"}
        for c in node["commits"]["nodes"]:
            c["commit"]["coderabbit"]["nodes"] = c["commit"]["cubic"]["nodes"] = []
            c["commit"]["author"] = {"user": {"login": "dependabot[bot]"}}
            c["commit"]["signature"] = {"isValid": True, "wasSignedByGitHub": True}
        node["commits"]["totalCount"] = len(node["commits"]["nodes"])
        self.api.pulls[("app", 143)] = node
        self.api.add("app", 143)
        self.api.compare = {main: {"ahead_by": 0}}
        self.git.answers[merge["oid"]] = []
        self.assertEqual(self.go()[0]["status"][0], "success")
        self.git.answers[merge["oid"]] = ["Package.swift"]
        self.assertEqual(self.go()[0]["status"][0], "pending")

    def test_text_that_others_wrote_is_not_repeated_as_it_is(self) -> None:
        odd = "@codex reads this <!-- x --> `|\n::error::[a](http://b) &#64;cubic-dev-ai\u202e" + "z" * 300
        self.node["baseRefName"] = "release/&#64;codex`@codex"
        self.node["head"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"] = [
            {"__typename": "CheckRun", "name": odd, "status": "COMPLETED", "conclusion": "FAILURE", "startedAt": None, "checkSuite": None}]
        self.node["reviews"] = {"nodes": [self.override(ME)]}
        self.node["comments"]["nodes"] = [comment_node(6, ME, "<!-- review-router:v1 {} -->", NOW - timedelta(minutes=2))]  # so it is updated
        op = self.go()[0]
        status, comment = op["status"][1], op["comment"]["body"].split("-->", 1)[1]
        log = [x for x in self.lines if "app#253" in x]
        row = self.summary.splitlines()[-1].strip("| ").split(" | ")
        self.assertEqual(len(row), 3)
        for text in (status, comment.replace(f"`{self.head[:7]}`", ""), *log, *row):
            self.assertNotRegex(text, r"[@`<>&\[\]|\u202e]")
        self.assertTrue(any("ignored" in x for x in self.lines))
        self.assertEqual(len(log), 1)
        self.assertRegex(status, r"^Waits for CI: codex reads this .*\.\.\. did not pass$")
        self.assertLessEqual(len(status), 140)
        self.assertIn("Waits for the CI checks.", comment)
        self.assertNotIn("codex", comment)

    def test_an_error_does_not_repeat_what_others_wrote(self) -> None:
        def odd(query: str, variables: Any = None) -> Any:
            raise ApiError("POST /graphql: no such thing as @codex `review`")
        real, self.api.graphql = self.api.graphql, lambda q, v=None: real(q, v) if '"cubic-config"' in q else odd(q)  # type: ignore[method-assign]
        self.go()
        self.assertTrue(any("could not be read" in x for x in self.lines))
        self.assertFalse(any("@codex" in x for x in self.lines))

    def test_when_the_write_token_ends(self) -> None:
        def said(ends: str | Exception) -> tuple[int, str]:
            self.api.ends, self.lines[:] = ends, []
            return router.expiry(self.api, "org", NOW, self.lines.append), " ".join(self.lines)
        self.assertEqual(said("2027-03-26 12:00:00 UTC"), (0, ""))
        self.assertEqual(said("2027-01-09 12:00:01 UTC"), (0, ""))
        for ends in ("2027-01-09 12:00:00 UTC", "2027-01-02 12:00:01 UTC", "2027-01-09 07:00:00 -0500"):
            code, text = said(ends)
            self.assertEqual((code, text[:11]), (0, "::warning::"), ends)
        for ends in ("2027-01-02 12:00:00 UTC", "2026-12-25 12:00:00 UTC", "some day", ApiError("GET: HTTP 401")):
            code, text = said(ends)
            self.assertEqual((code, text[:9]), (1, "::error::"), ends)
        self.assertEqual(said("")[0], 0)

    BUMP_FILE = ".github/workflows/public-hygiene.yml"
    PIN = "    uses: distronode-corporation/.github/.github/workflows/public-hygiene.yml@"

    def bump(self, old: str, new: str, status: str = "identical", forward: str = "ahead", more: str = "", **over: Any) -> tuple[str, str]:
        """The verdict on one changed line; `status` is where the new commit is, seen from main."""
        self.node["files"] = {"totalCount": 1, "pageInfo": {"hasNextPage": False}, "nodes": [{"path": self.BUMP_FILE, "additions": 1, "deletions": 1}]}
        self.node.update(over)
        self.api.add(".github")
        patch = f"@@ -48,7 +48,7 @@ jobs:\n       discussions: write\n-{old}\n+{new}\n{more}     secrets:"
        self.api.compare = {self.head: {"files": [{"filename": self.BUMP_FILE, "status": "modified", "patch": patch}]}}
        self.api.compared = {f"main...{'2' * 40}": {"status": status}, f"{'1' * 40}...{'2' * 40}": {"status": forward}}
        return tuple(self.go("app", ".github")[0]["status"])  # type: ignore[return-value]

    def test_a_new_version_of_our_text_check(self) -> None:
        old, new = self.PIN + "1" * 40, self.PIN + "2" * 40
        why = ("success", "Exempt: only a new version of our own text check")
        self.assertEqual(self.bump(old + " # v1.5.2", new + " # v1.5.5"), why)
        self.assertEqual(self.bump(old, new, "behind"), why)
        self.BUMP_FILE = ".github/workflows/public-text.yml"
        self.assertEqual(self.bump(old + " # v1.5.2", new + " # v1.5.5"), why)

    def test_what_is_not_only_a_new_version(self) -> None:
        old, new = self.PIN + "1" * 40, self.PIN + "2" * 40
        for status in ("ahead", "diverged", None):  # a commit of a fork, or of an unmerged branch
            self.assertEqual(self.bump(old, new, status)[0], "pending", status)
        self.assertEqual(self.bump(old, new, forward="behind")[0], "pending")  # back to an older version
        for name, a, b in (
            ("another workflow", old, new.replace("public-hygiene.yml", "other.yml")),
            ("another workflow on both sides", old.replace("public-hygiene.yml", "other.yml"), new.replace("public-hygiene.yml", "other.yml")),
            ("another repository", old, new.replace("distronode-corporation", "someone")),
            ("a branch", old, self.PIN + "main"),
            ("from a branch", self.PIN + "main", new),
            ("a short commit", old, self.PIN + "2" * 39),
            ("a with: line", "      strict: true", "      strict: false"),
            ("more on the line", old, new + " # v1\r    secrets: inherit"),
            ("another indentation", old, "  " + new),
        ):
            self.assertEqual(self.bump(a, b)[0], "pending", name)
        self.assertEqual(self.bump(old, new, more="+    secrets: inherit\n")[0], "pending")  # a second line, whatever the counts say
        self.assertEqual(self.bump(old, new, isCrossRepository=True, authorAssociation="CONTRIBUTOR")[0], "pending")
        self.node.update(isCrossRepository=False)
        self.assertEqual(self.bump(old, new)[0], "success")
        self.BUMP_FILE = ".github/workflows/check.yml"
        self.assertEqual(self.bump(old, new)[0], "pending")

    def test_a_new_version_that_cannot_be_checked(self) -> None:
        old, new = self.PIN + "1" * 40, self.PIN + "2" * 40
        real, self.api.get = self.api.get, None  # type: ignore[assignment]

        def get(path: str) -> Any:
            if "/.github/compare/" in path:
                raise ApiError("GET: HTTP 404")
            return real(path)
        self.api.get = get  # type: ignore[method-assign]
        self.assertEqual((self.bump(old, new)[0], self.status), ("pending", 0))
        self.assertTrue(any("could not be checked" in x for x in self.lines))
        self.api.get = real  # type: ignore[method-assign]
        self.assertEqual(self.bump(old, new)[0], "success")
        self.assertEqual(self.go("app")[0]["status"][0], "pending")  # .github itself was not read

    def test_bump_reads_one_plain_change(self) -> None:
        good = {"filename": "x", "status": "modified", "patch": f"-{self.PIN}{'1' * 40}\n+{self.PIN}{'2' * 40}"}
        self.assertEqual(router.bump([good]), ("1" * 40, "2" * 40))
        for bad in ([], [good, good], [{**good, "status": "renamed"}], [{**good, "previous_filename": "y"}], [{**good, "patch": None}],
                    [{**good, "patch": good["patch"].split("\n")[1]}]):
            self.assertIsNone(router.bump(bad), bad)

    def test_more_files_than_can_be_read(self) -> None:
        block = {"totalCount": 3000, "pageInfo": {"hasNextPage": True, "endCursor": "Y3Vyc29y"}, "nodes": [{"path": "Cargo.lock", "additions": 1, "deletions": 0}]}
        self.node.update(files=block, additions=9000, deletions=0)
        self.api.pages = {"files": block}
        op = self.go()[0]
        self.assertEqual((op["ask"]["body"], self.status), ("@codex review", 0))  # not "only ignored files", and not stuck

    def test_requests_per_pass(self) -> None:
        names = [f"r{i}" for i in range(router.MAX_ASKS + 1)]
        for n in names:
            self.api.pulls[(n, 1)] = {**copy.deepcopy(self.node), "number": 1}
            self.api.add(n, 1)
        ops = self.go(*names, live="all")
        self.assertEqual(sum(bool(o["ask"]) for o in ops), router.MAX_ASKS)
        self.assertIn("Waits for the next pass", ops[-1]["status"][1])

    def test_one_run_keeps_to_coderabbits_messages_an_hour(self) -> None:
        def go(sent: int, live: str = "all") -> list[str]:
            self.api.pulls.clear()
            old = copy.deepcopy(self.node)
            old["number"] = 1
            old["comments"]["nodes"] = [comment_node(100 + i, ME, "@coderabbitai help", NOW - timedelta(minutes=30)) for i in range(sent)]
            self.api.pulls[("app", 1)] = old
            for i in range(2, 6):
                self.api.pulls[("app", i)] = {**self.another(i), "author": {"__typename": "User", "login": f"u{i}"}}
            self.api.add("app", *range(1, 6))
            return [o["ask"]["bot"] for o in self.go(live=live) if o["ask"]]
        self.assertEqual(go(10), 5 * ["coderabbit"])
        for sent in (18, 19, 20):
            self.assertEqual(go(sent), (20 - sent) * ["coderabbit"] + (sent - 15) * ["cubic"], sent)
        self.lines.clear()
        self.assertEqual(go(19, live=""), [])  # only logged: takes none of them
        self.assertEqual(sum("would post: @coderabbitai" in x for x in self.lines), 5)

    def test_repositories_that_are_not_live_take_no_turn(self) -> None:
        names = [f"r{i}" for i in range(router.MAX_ASKS)] + ["app"]
        for n in names[:-1]:
            self.api.pulls[(n, 1)] = {**copy.deepcopy(self.node), "number": 1}
            self.api.add(n, 1)
        self.assertEqual([(o["repo"], bool(o["ask"])) for o in self.go(*names)], [("app", True)])
        for n in names[:-1]:  # and the limit of the live ones is not theirs
            self.api.pulls[("z" + n, 1)] = {**copy.deepcopy(self.node), "number": 1}
            self.api.add("z" + n, 1)
        self.lines.clear()
        self.go(*names, "z" + names[0], live=",".join(names[:-1]))
        self.assertTrue(any(x.startswith("[log only] zr0#1") and "would post" in x for x in self.lines))
        # Nor does a request that is only logged hold back the author's next one.
        self.api.pulls[("app", 254)] = self.another(254)
        self.api.add("app", 253, 254)
        self.lines.clear()
        self.go(live="")
        self.assertFalse(any("Next in line" in x for x in self.lines), self.lines)

    def two_on_one_head(self) -> dict[str, Any]:
        """App 254, with the head of 253, which CodeRabbit read for 254 only."""
        other = {**copy.deepcopy(self.node), "number": 254}
        head = next(c["commit"] for c in other["commits"]["nodes"] if c["commit"]["oid"] == self.head)
        done = {**CR_DONE, "status": "COMPLETED", "summary": re.sub(r"/pull/\d+", "/pull/254", CR_DONE["summary"])}
        head["coderabbit"] = {"nodes": [{"checkRuns": {"nodes": [done]}}]}
        self.api.pulls[("app", 254)] = other
        self.api.add("app", 253, 254)
        return other

    def test_one_status_for_two_pull_requests_with_one_head(self) -> None:
        other = self.two_on_one_head()
        ops = self.go()
        self.assertEqual([o["status"] and o["status"][0] for o in ops], ["pending", None])
        self.assertRegex(ops[0]["status"][1], "^#253, with the same commit: Asked C")
        # The other way around: 253 was read, and 254 was not.
        for node in (self.node, other):
            head = next(c["commit"] for c in node["commits"]["nodes"] if c["commit"]["oid"] == self.head)
            head["coderabbit"] = {"nodes": [{"checkRuns": {"nodes": [{**CR_DONE, "status": "COMPLETED", "summary": re.sub(r"/pull/\d+", "/pull/253", CR_DONE["summary"])}]}}]}
        ops = self.go()
        self.assertEqual([o["status"] and o["status"][0] for o in ops], [None, "pending"])
        self.assertRegex(ops[1]["status"][1], "^#254, with the same commit: ")
        other = self.two_on_one_head()
        # Both passed: one success.
        self.node["reviews"] = {"nodes": [self.override(OWNER)]}
        self.assertEqual([o["status"] and o["status"][0] for o in self.go()], ["success", None])
        other["head"] = copy.deepcopy(other["head"])
        # The other one could not be read.
        self.api.fail = "app254"
        self.assertEqual([o["status"] for o in self.go()], [["pending", "#254, with the same commit, could not be read"]])

    def entry(self, position: int, number: int, commit: str, head: str = "") -> dict[str, Any]:
        return {"position": position, "headCommit": {"oid": commit, "status": None}, "pullRequest": {"number": number, "headRefOid": head or self.head}}

    def queued(self, *passed: int, more: tuple[int, ...] = ()) -> None:
        """Open pull requests in the merge queue; `passed` with an override on their head."""
        for n in (*passed, *more):
            node = {**self.another(n), "isInMergeQueue": True}
            head = node["headRefOid"]
            node["head"]["nodes"][0]["commit"]["status"] = {"context": {"state": "SUCCESS", "description": ""}}
            node["reviews"] = {"nodes": [self.override(OWNER, commit={"oid": head})] if n in passed else []}
            self.api.pulls[("app", n)] = node

    def groups(self) -> list[tuple[int, str, str]]:
        return [(o["number"], *o["status"]) for o in self.go() if o["kind"] == "group"]

    def test_merge_groups(self) -> None:
        self.queued(7, 8, 10, more=(9,))
        queue = [self.entry(i, n, str(i) * 40, f"{n:040x}") for i, n in ((2, 8), (1, 7), (3, 9), (4, 10))]
        self.api.add("app", 7, 8, 9, 10, queue=[*queue, {"position": 5, "headCommit": None, "pullRequest": None}])
        found = self.groups()
        self.assertEqual([x[:2] for x in found], [(7, "success"), (8, "success"), (9, "pending"), (10, "pending")])
        self.assertIn("#9", found[3][2])
        self.api.writes.clear()
        self.act([o for o in self.go() if o["kind"] == "group"][:1])
        self.assertEqual(self.api.writes[0][1], f"/repos/org/app/statuses/{'1' * 40}")
        self.assertEqual(self.go(live=""), [])

    def test_a_merge_group_goes_by_this_pass_alone(self) -> None:
        self.queued(7)
        self.api.add("app", 7, queue=[self.entry(1, 7, "1" * 40, f"{7:040x}")])
        self.assertEqual(self.groups()[0][1], "success")
        # Its head still has the success of an earlier pass.
        self.api.pulls[("app", 7)]["reviews"]["nodes"][0]["state"] = "DISMISSED"
        self.assertEqual(self.groups(), [(7, "pending", "No bot review yet of #7")])
        self.queued(7)
        self.api.fail = "app7"  # not read in this pass
        self.assertEqual(self.groups()[0][1], "pending")
        self.api.fail = ""
        self.api.add("app", 7, queue=[self.entry(1, 7, "1" * 40, "e" * 40)])  # queued with another head
        self.assertEqual(self.groups()[0][1], "pending")

    def test_a_merge_group_status_is_not_written_twice(self) -> None:
        self.queued(7)
        e = self.entry(1, 7, "1" * 40, f"{7:040x}")
        self.api.add("app", 7, queue=[e])
        _, state, why = self.groups()[0]
        e["headCommit"]["status"] = {"context": {"state": state.upper(), "description": why}}
        self.assertEqual(self.groups(), [])

    def test_a_merge_from_main_is_looked_at(self) -> None:
        node = copy.deepcopy(PULLS["district-core-swift-143"])
        merge = node["commits"]["nodes"][-1]["commit"]
        self.api.pulls[("app", 143)] = node
        self.api.add("app", 143)
        self.api.compare = {merge["parents"]["nodes"][1]["oid"]: {"ahead_by": 0}}
        self.git.answers[merge["oid"]] = []
        ops = self.go()
        self.assertEqual((ops[0]["status"][0], self.git.closed), ("success", 1))
        self.act(ops)  # what git said is handed over
        self.assertEqual(self.states()[-1][1], "success")
        with mock.patch.object(merges.subprocess, "run") as run:
            answers, self.git.answers = self.git.answers, {}
            self.act(ops)
            self.assertEqual((self.states()[-1][1], run.called), ("pending", False))
            self.git.answers = answers
        for failures, state in ((1, "success"), (2, "pending")):  # one more try, and no third
            self.git.failures = failures
            self.assertEqual(self.go()[0]["status"][0], state)
        self.git.answers[merge["oid"]] = ["Sources/A.swift"]
        self.assertEqual(self.go()[0]["status"][0], "pending")
        self.git.answers.clear()
        self.assertEqual((self.go()[0]["status"][0], self.status), ("pending", 0))
        self.assertTrue(any("could not be looked at (git x), so it counts as new code" in x for x in self.lines), self.lines)

    def test_more_than_a_page_of_open_pull_requests(self) -> None:
        def page(more: bool, *numbers: int) -> dict[str, Any]:
            nodes = [{"number": n, "isDraft": False, "baseRefName": "main", "headRefOid": f"{n:040x}"} for n in numbers]
            return {"pageInfo": {"hasNextPage": more, "endCursor": "Y3Vyc29y"}, "nodes": nodes}
        pages = snapshot.MAX_OPEN_PAGES
        self.assertEqual(pages, 9)  # and the first: 1,000
        for n in range(1, pages + 1):
            self.api.pulls[("app", n)] = self.another(n)
        numbers = [*range(1, pages + 1), 253]
        self.api.repos["app"]["open"]["pageInfo"]["hasNextPage"] = True
        self.api.more = [page(n < pages, n) for n in range(1, pages + 1)]
        self.assertEqual(([o["number"] for o in self.go()], self.status), (numbers, 0))
        # More than the bound: the run is red, and every one that was read is decided.
        self.api.more = [page(True, n) for n in range(1, pages + 1)]
        self.assertEqual(([o["number"] for o in self.go()], self.status), (numbers, 1))
        self.assertTrue(any("::error::app: more than 10 open pull requests" in x for x in self.lines))

    def crowd(self, count: int, *names: str) -> None:
        """`count` open pull requests in each repository; the higher the number, the longer
        ago it changed."""
        for name in names:
            for n in range(1, count + 1):
                self.api.pulls[(name, n)] = self.another(n)
            self.api.add(name, *range(1, count + 1))
            for x in self.api.repos[name]["open"]["nodes"]:
                x["updatedAt"] = ago(x["number"]).isoformat()

    def read_in(self, run: int, *names: str) -> set[tuple[str, int]]:
        self.run_number = run
        self.lines.clear()
        self.api.queries.clear()
        self.go(*names, live="")
        self.assertEqual(self.status, 0)
        return {(name, int(n)) for q in self.api.queries for name, n in re.findall(r'name: "([^"]+)"\) \{ pullRequest\(number: (\d+)\)', q)}

    def test_up_to_the_limit_every_one_is_read(self) -> None:
        self.assertEqual(snapshot.MAX_FULL, 60)
        self.crowd(30, "app", "lib")
        for run in (0, 1):
            self.assertEqual(len(self.read_in(run, "app", "lib")), 60)
            self.assertFalse(any("wait for a later run" in x for x in self.lines))

    def test_more_than_one_run_reads(self) -> None:
        self.crowd(150, "app", "lib")
        seen: set[tuple[str, int]] = set()
        for run in range(1000, 1016):
            found = self.read_in(run, "app", "lib")
            self.assertEqual(len(found), 60)
            self.assertLessEqual({(name, n) for name in ("app", "lib") for n in range(1, 20)}, found)  # changed last
            self.assertIn("240 open pull requests wait for a later run, at most 16 from now; they keep the status they have", self.lines)
            seen |= found
        self.assertEqual(len(seen), 300)  # each had its turn

    def test_the_queue_and_the_same_head_are_always_read(self) -> None:
        self.crowd(100, "app")
        self.api.repos["app"]["mergeQueue"]["entries"]["nodes"] = [
            self.entry(1, 97, "1" * 40, f"{97:040x}"), {"position": 2, "headCommit": None, "pullRequest": {"number": 99, "headRefOid": f"{99:040x}"}}]
        for n in (1, 98):  # 98 has the head of one that is read
            self.api.pulls[("app", n)]["headRefOid"] = self.api.repos["app"]["open"]["nodes"][n - 1]["headRefOid"] = "9" * 40
        for run in range(8):
            self.assertLessEqual({("app", n) for n in (1, 97, 98, 99)}, self.read_in(run))

    def test_one_that_waits_gets_no_status_and_no_request(self) -> None:
        self.crowd(100, "app")
        ops = self.go()
        self.assertEqual((len(ops), self.status), (60, 0))
        self.assertNotIn("could not be read", "\n".join(self.lines))

    def test_closed_ones_leave_room_for_open_ones(self) -> None:
        self.crowd(50, "app")
        self.api.repos["app"]["closed"]["nodes"] = [{"number": n, "updatedAt": ago(n - 200).isoformat(), "commits": {"nodes": []}} for n in range(201, 241)]
        for n in range(201, 241):
            self.api.pulls[("app", n)] = self.another(n)
        self.assertEqual(self.read_in(3), {("app", n) for n in [*range(1, 51), *range(201, 211)]})
        closed = self.api.repos["app"]["closed"]
        self.crowd(80, "app")
        self.api.repos["app"]["closed"] = closed
        self.assertEqual(len(self.read_in(3)), 60)  # both kinds together

    def test_a_turn_comes_whatever_opens_meanwhile(self) -> None:
        def turn(count: int, run: int) -> tuple[set[int], int]:
            r = snapshot.Repo("app", "main", [], [], ignored.Rules([]), heads={n: f"{n:040x}" for n in range(1, count + 1)},
                              changed={n: ago(n) for n in range(1, count + 1)})
            snap = snapshot.Snapshot([r])
            snapshot.choose(snap, run)
            return set(r.wanted), snap.turns
        for first in range(70, 100):
            seen: set[int] = set()
            most = 1
            for i in range(32):
                found, turns = turn(first + 15 * i, 7 * first + i)
                seen, most = seen | found, max(most, turns)
            self.assertLessEqual(most, 32)
            self.assertLessEqual(set(range(1, first + 1)), seen)
        self.assertEqual(len(turn(1000, 5)[0]), 60)

    def test_more_comments_than_are_read(self) -> None:
        self.node["comments"]["pageInfo"] = {"hasPreviousPage": True, "startCursor": "Y3Vyc29y"}
        self.api.pages = {"comments": {"pageInfo": {"hasPreviousPage": True, "startCursor": "Y3Vyc29y"}, "nodes": [comment_node(5, ME, "x", NOW)]}}
        op = self.go()[0]
        self.assertEqual((op["ask"], op["comment"], self.status), (None, None, 0))
        self.assertEqual(op["status"], ["pending", "Too many comments to read them all, so no request: an earlier one could be missing"])
        self.assertEqual(len([q for q in self.api.queries if "last: 100, before:" in q]), snapshot.MAX_PAGES)
        self.node["reviews"] = {"nodes": [self.override(OWNER)]}  # and it is still decided
        self.assertEqual(self.go()[0]["status"][0], "success")

    def test_long_pull_requests_are_read_to_the_end(self) -> None:
        self.node["comments"]["pageInfo"] = {"hasPreviousPage": True, "startCursor": "Y3Vyc29y"}
        self.api.pages = {"comments": {"pageInfo": {"hasPreviousPage": False}, "nodes": [comment_node(5, ME, "@codex review", NOW - timedelta(minutes=3))]}}
        self.assertIn("Asked Codex at 11:57 UTC", self.go()[0]["status"][1])

    def test_long_lists_of_checks_are_read_to_the_end(self) -> None:
        commit = self.node["head"]["nodes"][0]["commit"]
        commit["statusCheckRollup"]["contexts"]["pageInfo"] = {"hasNextPage": True, "endCursor": "Y3Vyc29y"}
        late = {"__typename": "CheckRun", "name": "late", "status": "IN_PROGRESS", "conclusion": None, "startedAt": None, "checkSuite": None}
        page = {"oid": self.head, "statusCheckRollup": {"contexts": {"pageInfo": {"hasNextPage": False}, "nodes": [late]}}}
        self.api.pages = {"commits": {"nodes": [{"commit": page}]}}
        self.assertIn("late not finished", self.go()[0]["status"][1])
        page["oid"] = OLD
        self.assertEqual(([o["status"] for o in self.go()], self.status), ([["pending", router.UNREAD]], 1))
        self.assertTrue(any("the head moved" in x for x in self.lines))

    def test_one_that_cannot_be_read_does_not_keep_its_success(self) -> None:
        self.two_on_one_head()
        self.api.pulls[("app", 7)] = self.another(7)
        self.api.add("app", 253, 254, 7)
        self.api.fail = "app7"
        mine = [o for o in self.go() if o["number"] == 7]
        self.assertEqual([(o["head"], o["status"], o["ask"], o["comment"]) for o in mine], [(f"{7:040x}", ["pending", router.UNREAD], None, None)])
        self.act(mine)
        self.assertEqual(self.states(), [(f"{7:040x}"[:7], "pending")])
        self.assertEqual(self.go(live=""), [])
        self.api.fail = "app254"  # the other one with its head speaks for it
        self.assertEqual([o["number"] for o in self.go() if o["status"] and o["status"][1] == router.UNREAD], [])
        # One whose turn it is not was not tried, so it keeps what it has.
        self.api.fail = ""
        with mock.patch.object(router, "choose", side_effect=lambda snap, run: snap.repos[0].wanted.append(253)):
            self.assertEqual({o["number"] for o in self.go()}, {253})

    def test_a_base_branch_with_a_sign_in_its_name(self) -> None:
        paths: list[str] = []
        p = router.Pass(self.api, router.Config.from_env({"OWNER": "org"}, ["app"]), snapshot.Snapshot(), NOW, FakeGit(), self.lines.append)
        with mock.patch.object(self.api, "get", side_effect=lambda path: paths.append(path) or {}):
            p._compare("app", "release/x#y", HEAD, 1)
            p._compare("app", "release/9.2", HEAD, 1)
        self.assertEqual(paths, [f"/repos/org/app/compare/release/{b}...{HEAD}?per_page=1" for b in ("x%23y", "9.2")])

    def test_limits_known_from_elsewhere(self) -> None:
        # cubic said its day on a pull request that is closed by now; CodeRabbit is out for this author here.
        run = {**CUBIC_LIMITED, "status": "COMPLETED"}
        self.api.repos["app"]["closed"]["nodes"] = [
            {"number": 5, "updatedAt": "2026-12-20T00:00:00Z", "commits": {"nodes": [{"commit": {"oid": OLD, "cubic": {"nodes": [{"checkRuns": {"nodes": [run]}}]}}}]}}]
        other = {**copy.deepcopy(self.node), "number": 252}
        other["comments"]["nodes"] = [comment_node(3, CODERABBIT, CR_LIMIT_NOTE, NOW - timedelta(minutes=5), "Bot")]
        self.api.pulls[("app", 252)] = other
        self.api.add("app", 253)
        self.api.repos["app"]["closed"]["nodes"] += [
            {"number": 252, "updatedAt": (NOW - timedelta(minutes=5)).isoformat(), "commits": {"nodes": [{"commit": {"oid": OLD, "cubic": {"nodes": [{"checkRuns": {"nodes": [run]}}]}}}]}}]
        self.assertEqual(self.go()[0]["ask"]["body"], "@codex review")
        self.assertTrue(any("cubic is out of lines this month: not asked before 7 January 2027" in x for x in self.lines))

    def test_the_message_limit_is_the_accounts(self) -> None:
        note = CR_CHAT_LIMIT.replace("2026-12-20 02:12:09", "2026-12-26 12:40:00")
        self.api.pulls[("two", 1)] = {**copy.deepcopy(self.node), "number": 1}
        self.api.add("two", 1)
        self.node["comments"]["nodes"] = [comment_node(1, CODERABBIT, note, NOW - timedelta(minutes=4), "Bot")]
        ops = self.go("app", "two", live="two")
        self.assertEqual(ops[0]["ask"]["body"], "@cubic-dev-ai review this PR")

    def test_the_comment_tells_what_the_bots_said(self) -> None:
        self.node["comments"]["nodes"] = [comment_node(1, ME, "@coderabbitai review", NOW - timedelta(minutes=9)),
                                          comment_node(2, CODERABBIT, CR_LIMIT_NOTE, NOW - timedelta(minutes=8), "Bot")]
        body = self.go()[0]["comment"]["body"]
        self.assertIn("- CodeRabbit is out of reviews (11:52 UTC)", body)

    def test_no_comment_without_a_request(self) -> None:
        self.node["comments"]["nodes"] = [comment_node(1, ME, "@coderabbitai review", NOW - timedelta(minutes=1))]
        op = self.go()[0]
        self.assertEqual((op["status"][0], op["ask"], op["comment"]), ("pending", None, None))

    def test_github_cannot_be_read(self) -> None:
        def down(*_: Any) -> Any:
            raise ApiError("POST /graphql: HTTP 502")
        self.api.graphql = down  # type: ignore[method-assign]
        self.assertEqual((self.go(), self.status), ([], 1))

    def test_a_silent_and_an_unset_codex_are_reported_once_for_all(self) -> None:
        self.node["comments"]["nodes"] = [comment_node(1, ME, "@codex review", NOW - timedelta(minutes=30)),
                                          comment_node(2, CODEX, "Create a Codex account and connect it.", NOW - timedelta(minutes=29), "Bot")]
        self.go()
        self.assertTrue(any(x.startswith("::error::Codex is not set up") for x in self.lines))

    def test_configuration(self) -> None:
        def config(**env: str) -> router.Config:
            return router.Config.from_env(env, ["app", "two"])
        self.assertFalse(config().is_live("app"))
        self.assertFalse(config(REVIEW_ROUTER_LIVE="", HAS_TOKEN="true").is_live("app"))
        self.assertTrue(config(REVIEW_ROUTER_LIVE="app, two", HAS_TOKEN="true").is_live("two"))
        self.assertFalse(config(REVIEW_ROUTER_LIVE="app", HAS_TOKEN="true").is_live("two"))
        self.assertEqual(config(REVIEW_ROUTER_BOTS="codex,cubic,codex").order, ["codex", "cubic"])
        self.assertEqual((config().quiet, config().patience), (timedelta(minutes=5), timedelta(0)))
        self.assertEqual([config(REVIEW_ROUTER_LARGE_LINES=x).large for x in ("", "0", "250")], [1000, 0, 250])
        self.assertEqual(config(REVIEW_ROUTER_PATIENCE_MINUTES="15").patience, timedelta(minutes=15))
        for bad in ({"REVIEW_ROUTER_LIVE": "typo"}, {"REVIEW_ROUTER_LIVE": "all,app"}, {"REVIEW_ROUTER_BOTS": "x"},
                    {"REVIEW_ROUTER_LIVE": " "}, {"REVIEW_ROUTER_LIVE": " , ,"}, {"REVIEW_ROUTER_LIVE": " ", "DRY_RUN": "true"},
                    {"REVIEW_ROUTER_PATIENCE_MINUTES": "-1"}, {"REVIEW_ROUTER_LARGE_LINES": "1k"}, {"REVIEW_ROUTER_PATIENCE_MINUTES": "121"}, {"REVIEW_ROUTER_QUIET_MINUTES": "x"}, {"REVIEW_ROUTER_QUIET_MINUTES": "999"}):
            with self.assertRaises(ValueError):
                config(**bad)

    def test_a_plan_that_is_not_ours(self) -> None:
        with self.assertRaises(ValueError):
            self.act([{"repo": "../x", "number": 1, "head": "1" * 40}])

    def test_the_plan_hands_over_settings_and_merges(self) -> None:
        self.git.known[("app", HEAD)] = ["a.py"]
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(router, "Http", lambda token: self.api), mock.patch.object(router, "Merges", lambda home: self.git), \
                mock.patch.object(router, "load_repos", lambda: ["app"]), contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(router, "choose", side_effect=snapshot.choose) as choose, \
                mock.patch.dict(os.environ, {"GH_TOKEN": "a-token", "OWNER": "org", "REVIEW_ROUTER_ACCOUNT": ME, "REVIEW_ROUTER_LARGE_LINES": "7", "GITHUB_RUN_NUMBER": "41"}, clear=True):
            self.assertEqual(router.main(["router.py", "plan", os.path.join(folder, "plan.json")]), 0)
            with open(os.path.join(folder, "plan.json"), encoding="utf-8") as f:
                text = f.read()
        made = json.loads(text)
        self.assertEqual((made["merges"], made["repos"], choose.call_args.args[1]), ([["app", HEAD, ["a.py"]]], ["app"], 41))
        self.assertEqual({k: v for k, v in made["env"].items() if v}, {"OWNER": "org", "REVIEW_ROUTER_ACCOUNT": ME, "REVIEW_ROUTER_LARGE_LINES": "7"})
        self.assertNotIn("a-token", text)
        # Every setting that a decision reads is among them.
        self.assertEqual(set(re.findall(r'"([A-Z][A-Z_]+)"', inspect.getsource(router.Config.from_env))), set(router.SETTINGS))

    def test_the_command(self) -> None:
        def http(token: str) -> Any:
            tokens.append(token)
            return self.api
        tokens: list[str] = []

        def run(*argv: str, **env: str) -> tuple[int, str]:
            out = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), mock.patch.object(router, "Http", http):
                code = router.main(["router.py", *argv])
            return code, out.getvalue()
        with tempfile.TemporaryDirectory() as folder:
            file = os.path.join(folder, "plan.json")
            self.assertEqual(run()[0], 2)
            self.assertEqual(run("act", file, OWNER="org"), (0, "No token to write with: this run only logs.\n"))
            self.assertEqual(run("act", file, GH_TOKEN="t", OWNER="org"), (0, "No plan was made: nothing to write.\n"))
            self.assertEqual(run("plan", file, GH_TOKEN="t", OWNER="org")[0], 1)
            with mock.patch.object(router, "load_repos", lambda: ["app"]):
                code, text = run("plan", file, GH_TOKEN="t", OWNER="org", REVIEW_ROUTER_ACCOUNT=ME, REVIEW_ROUTER_LIVE="app", HAS_TOKEN="true",
                                 GITHUB_STEP_SUMMARY=os.path.join(folder, "summary.md"))
            self.assertEqual((code, self.api.writes), (0, []), text)
            self.assertTrue(os.path.getsize(os.path.join(folder, "summary.md")))
            tokens.clear()
            self.assertEqual(run("act", file, GH_TOKEN="t", READ_TOKEN="r", OWNER="org")[0], 0)
            self.assertEqual(tokens, ["t", "r"])
            self.assertTrue(self.api.writes)
            self.api.writes.clear()
            self.api.ends = "2020-01-01 00:00:00 UTC"  # red, but it did its work first
            code, text = run("act", file, GH_TOKEN="t", OWNER="org")
            self.assertEqual((code, bool(self.api.writes)), (1, True))
            self.assertIn("::error::The write token ends on 1 January 2020", text)

    def test_the_list_of_repositories(self) -> None:
        names = router.load_repos()
        self.assertEqual((len(names), len(set(names))), (19, 19))

    def test_drafts_and_other_bases(self) -> None:
        self.assertTrue(snapshot.considered("release/2", False, "main") and snapshot.considered("main", False, "main"))
        self.assertFalse(snapshot.considered("main", True, "main") or snapshot.considered("feat/x", False, "main"))


class Workflow(unittest.TestCase):
    """The parts of the workflow that keep the write token where it belongs."""

    def setUp(self) -> None:
        path = os.path.join(HERE, "..", "workflows", "review-router.yml")
        if not os.path.exists(path):
            self.skipTest("only the review-router directory is checked out")
        with open(path, encoding="utf-8") as f:
            self.text = f.read()

    def test_the_secret_reaches_one_step(self) -> None:
        uses = [x.strip() for x in self.text.splitlines() if "secrets." in x and not x.strip().startswith("#")]
        self.assertEqual(uses, ["HAS_TOKEN: ${{ secrets.REVIEW_ROUTER_TOKEN != '' }}", "GH_TOKEN: ${{ secrets.REVIEW_ROUTER_TOKEN }}"])
        step = self.text[self.text.index("GH_TOKEN: ${{ secrets.REVIEW_ROUTER_TOKEN }}"):]
        self.assertIn("router.py act", step.split("- name:")[0])
        self.assertIn("READ_TOKEN: ${{ github.token }}", step.split("- name:")[0])

    def test_the_secret_is_the_environments(self) -> None:
        job = self.text[self.text.index("\n  route:"):self.text.index("\n    steps:")]
        self.assertIn("\n    environment:\n      name: review-router\n      deployment: false\n", job)

    def test_a_fork_does_not_run_it(self) -> None:
        job = self.text[self.text.index("\n  route:"):self.text.index("\n    steps:")]
        self.assertIn("\n    if: github.repository_owner == 'distronode-corporation'\n", job)

    def test_the_writing_step_is_skipped_without_a_token(self) -> None:
        act = self.text[self.text.index("- name: Act"):]
        self.assertIn("if: ${{ !cancelled() && steps.token.outputs.there == 'true' }}", act)

    def test_nothing_from_a_pull_request_starts_it(self) -> None:
        self.assertEqual(re.findall(r"(?m)^  (\w+):", self.text[self.text.index("\non:"):self.text.index("\npermissions:")]), ["schedule", "workflow_dispatch"])
        self.assertIn("\npermissions: {}\n", self.text)


if __name__ == "__main__":
    unittest.main()
