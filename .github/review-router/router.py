#!/usr/bin/env python3
"""The review router: exactly one AI review of each pull request's latest code.

    python3 router.py plan PLAN.json    read GitHub, decide, log, write the plan
    python3 router.py act PLAN.json     carry the plan out

Called every few minutes by `.github/workflows/review-router.yml`. The two halves are two
steps because they hold two tokens: `plan` reads public data with the job's own token, and
only `act` ever sees the token that can write (GH_TOKEN; empty: nothing is written).

    REVIEW_ROUTER_LIVE            repositories it may act on, comma-separated, or `all`.
                                  Empty, the default: it logs what it would do.
    REVIEW_ROUTER_BOTS            the bots to use, in order (default: coderabbit,cubic,codex)
    REVIEW_ROUTER_QUIET_MINUTES   how long a head must stand before a review (default: 5)
    REVIEW_ROUTER_ACCOUNT         the login the requests are posted from
    DRY_RUN                       `true`: this run acts on nothing, whatever the above says

It never approves, merges, pushes, resolves a thread or touches a label. Its only writes
are the ones in act(): a commit status, a request to a bot, and one comment per pull
request that it keeps up to date.

Exit status: 0 when everything was read and written (or only logged), 1 otherwise. One
repository or pull request that fails never stops the others.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

# `python3 -I` leaves the script's own directory out of the path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bots
from bots import BOTS, View
from decide import Decision, Facts, clock, decide
from github import Api, ApiError, Http
from snapshot import CONTEXT, PullRequest, Reader, Repo, Snapshot

# Requests per pass; the rest wait for the next one.
MAX_ASKS = 6
MARKER = re.compile(r"<!-- review-router:v1 (\{[^\n]*?\}) -->")
SHA = re.compile(r"[0-9a-f]{40}")


@dataclass
class Config:
    owner: str
    live: set[str]
    everywhere: bool
    order: list[str]
    quiet: timedelta
    account: str
    has_token: bool

    @classmethod
    def from_env(cls, env: dict[str, str], repos: list[str]) -> "Config":
        def names(key: str, default: str = "") -> list[str]:
            return [x.strip() for x in (env.get(key) or default).split(",") if x.strip()]

        live = names("REVIEW_ROUTER_LIVE")
        unknown = [x for x in live if x != "all" and x not in repos]
        if unknown:
            raise ValueError(f"REVIEW_ROUTER_LIVE names {', '.join(unknown)}, not in repos.txt")
        if "all" in live and len(live) > 1:
            raise ValueError("REVIEW_ROUTER_LIVE is either `all` or a list of repositories")
        order = list(dict.fromkeys(names("REVIEW_ROUTER_BOTS", ",".join(BOTS))))
        if bad := [x for x in order if x not in BOTS]:
            raise ValueError(f"REVIEW_ROUTER_BOTS names {', '.join(bad)}; known: {', '.join(BOTS)}")
        minutes = env.get("REVIEW_ROUTER_QUIET_MINUTES") or "5"
        if not minutes.isdigit() or int(minutes) > 120:
            raise ValueError("REVIEW_ROUTER_QUIET_MINUTES is a number of minutes, at most 120")
        if (env.get("DRY_RUN") or "").lower() == "true":
            live = []
        return cls(owner=env.get("OWNER") or "", live=set(live), everywhere=live == ["all"], order=order,
                   quiet=timedelta(minutes=int(minutes)), account=env.get("REVIEW_ROUTER_ACCOUNT") or "",
                   has_token=(env.get("HAS_TOKEN") or "").lower() == "true")

    def is_live(self, repo: str) -> bool:
        return self.has_token and (self.everywhere or repo in self.live)


def load_repos() -> list[str]:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "repos.txt")
    with open(path, encoding="utf-8") as f:
        return [name for line in f if (name := line.split("#", 1)[0].strip())]


# --- the router's own comment -------------------------------------------------------------


@dataclass
class Own:
    id: int
    body: str
    asked: list[dict[str, Any]] = field(default_factory=list)


def own_comment(pr: PullRequest, account: str, out: Callable[[str], None]) -> Own | None:
    """The router's comment on a pull request, with the requests it says it made.

    People and other tools post from the same account, so the login proves nothing, and
    neither does the marker. A request listed there is believed only when the request
    itself is on the pull request: same comment, same account, same bot. Nothing else in
    the marker is read, and no verdict is ever taken from it."""
    for c in pr.comments:
        m = MARKER.search(c.body)
        if not m or c.bot or c.author != account or c.editor not in ("", account):
            continue
        own = Own(c.id, c.body)
        try:
            claims = json.loads(m[1]).get("asked")
        except (ValueError, AttributeError):
            claims = None
        real = {x.id: x for x in pr.comments if x.author == account and not x.bot}
        for claim in claims if isinstance(claims, list) else []:
            if not isinstance(claim, dict) or claim.get("bot") not in BOTS or not isinstance(claim.get("id"), int):
                continue
            request = real.get(claim["id"])
            if request and BOTS[claim["bot"]].trigger.search(request.body) and SHA.fullmatch(str(claim.get("head"))):
                own.asked.append({"bot": claim["bot"], "id": claim["id"], "head": claim["head"]})
            else:
                out(f"{pr.where}: the router's comment claims a request to {claim['bot']} that is not there; ignored")
        return own
    return None


def own_body(pr: PullRequest, d: Decision, asked: list[dict[str, Any]], views: dict[str, View], now: datetime) -> str:
    """The comment's text. Names no bot with an at sign, which would ask it for a review."""
    mark = json.dumps({"asked": asked[-20:], "head": pr.head}, separators=(",", ":"), sort_keys=True)
    lines = [f"<!-- review-router:v1 {mark} -->", "**Review router**: one AI review bot reads the latest commit of this pull request.", "",
             f"`{pr.head[:7]}`: {d.why}."]
    said = [f"- {v.bot.name} {v.answer.why} ({clock(v.answer.at, now)})" for v in views.values() if v.answer and v.answer.at >= pr.pushed]
    if said and d.state != "success":
        lines += ["", *said]
    return "\n".join(lines) + "\n"


# --- one pass -----------------------------------------------------------------------------


def _lines(files: list[dict[str, Any]]) -> dict[str, tuple[Any, Counter[str]]] | None:
    """Each changed file with its added and removed lines, without their positions and
    surroundings, which a merge from the base branch moves. A file GitHub shows no lines of
    (binary, or too large) counts as one line, its content. None: too many files to tell."""
    if len(files) >= 300:
        return None
    out: dict[str, tuple[Any, Counter[str]]] = {}
    for f in files:
        lines = [x for x in f["patch"].split("\n") if x[:1] in ("+", "-")] if f.get("patch") else [f"content {f.get('sha')}"]
        out[f["filename"]] = ((f.get("status"), f.get("previous_filename")), Counter(lines))
    return out


def nothing_new(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> bool:
    """Whether the change after a merge holds no line it did not hold before. It may hold
    fewer: a changelog heading, say, that the base branch has by now."""
    old, new = _lines(before), _lines(after)
    return old is not None and new is not None and all(
        name in old and old[name][0] == kind and lines <= old[name][1] for name, (kind, lines) in new.items())


class Pass:
    def __init__(self, api: Api, config: Config, snap: Snapshot, now: datetime, out: Callable[[str], None] = print) -> None:
        self.api, self.config, self.snap, self.now, self.out = api, config, snap, now, out
        self.plan: list[dict[str, Any]] = []
        self.rows: list[tuple[str, str, str]] = []
        self.verdicts: dict[tuple[str, int, str], str] = {}
        self.asks = 0
        self.compares = 0

    def _compare(self, repo: str, base: str, sha: str, size: int) -> dict[str, Any]:
        self.compares += 1
        return self.api.get(f"/repos/{self.config.owner}/{repo}/compare/{base}...{sha}?per_page={size}") or {}

    def _facts(self, repo: Repo, pr: PullRequest, common: dict[str, Any]) -> Facts:
        def in_base(sha: str) -> bool:
            return self._compare(repo.name, pr.base, sha, 1).get("ahead_by") == 0

        def same_change(old: str, new: str) -> bool:
            return nothing_new(*(self._compare(repo.name, pr.base, s, 100).get("files") or [] for s in (old, new)))

        free = dict(common["free_at"])
        if (pr.repo, pr.author) in common["coderabbit"] and "coderabbit" not in free:
            free["coderabbit"] = (common["coderabbit"][(pr.repo, pr.author)], "is out of reviews")
        busy = common["busy"].get((pr.repo, pr.author), "")
        return Facts(now=self.now, order=self.config.order, quiet=self.config.quiet, required=repo.required,
                     owners=repo.owners or self.snap.default_owners, coderabbit_ignores=repo.coderabbit_ignores,
                     cubic_ignores=self.snap.cubic_ignores, free_at=free,
                     coderabbit_busy_with=busy if busy != pr.where else "", in_base=in_base, same_change=same_change)

    def _common(self, views: dict[str, dict[str, View]]) -> dict[str, Any]:
        """What the bots said anywhere, which holds for every pull request."""
        now, account = self.now, self.config.account
        prs = [pr for r in self.snap.repos for pr in r.prs + r.recent]
        free: dict[str, tuple[datetime, str]] = {}
        for key in BOTS:
            if until := bots.down_until([v[key] for v in views.values()], now):
                free[key] = (until, "did not answer")
        if until := bots.coderabbit_messages_free_at(prs, account, now):
            free["coderabbit"] = (until, "takes no more messages this hour")
        if until := bots.cubic_free_at(prs, [x for r in self.snap.repos for x in r.old_cubic_runs], now):
            free["cubic"] = (until, "is out of lines this month")
        if codex := bots.codex_free_at(prs, now):
            free["codex"] = (codex[0], codex[1].why)
            if codex[1].kind == "setup":
                self.out(f"::error::Codex {codex[1].why}: requests to it do nothing until that is fixed")
        busy = {(pr.repo, pr.author): pr.where for pr in prs
                if views[pr.where]["coderabbit"].busy_since or views[pr.where]["coderabbit"].waiting}
        return {"free_at": free, "coderabbit": bots.coderabbit_free_at(prs, now), "busy": busy}

    def run(self) -> None:
        views = {pr.where: {k: bots.read(b, pr, self.config.account, self.now) for k, b in BOTS.items()}
                 for r in self.snap.repos for pr in r.prs + r.recent}
        common = self._common(views)
        for key, (until, why) in sorted(common["free_at"].items()):
            self.out(f"{BOTS[key].name} {why}: not asked before {clock(until, self.now)}")
        for repo in self.snap.repos:
            for pr in sorted(repo.prs, key=lambda p: p.number):
                try:
                    self._one(repo, pr, views[pr.where], common)
                except (ApiError, KeyError, TypeError) as e:
                    self.snap.errors.append(f"{pr.where}: could not be decided ({type(e).__name__}: {e})")
            self._queue(repo)

    def _one(self, repo: Repo, pr: PullRequest, views: dict[str, View], common: dict[str, Any]) -> None:
        d = decide(pr, views, self._facts(repo, pr, common))
        if d.ask and self.asks >= MAX_ASKS:
            d = Decision("pending", "Waits for the next pass: enough requests in this one", log=d.log)
        if d.ask:
            self.asks += 1
            if d.ask.bot.key == "coderabbit":
                common["busy"][(pr.repo, pr.author)] = pr.where
        self.verdicts[(pr.repo, pr.number, pr.head)] = d.state
        live = self.config.is_live(pr.repo)
        self.out(f"{'' if live else '[log only] '}{pr.where} {pr.head[:7]}: {d.state}: {d.why}"
                 + (f" [would post: {d.ask.body}]" if d.ask and not live else f" [posts: {d.ask.body}]" if d.ask else ""))
        for line in d.log:
            self.out(f"    {line}")
        for fault in d.faults:
            self.out(f"::error::{pr.where}: {fault}")
        self.rows.append((pr.where, d.state, d.why))
        own = own_comment(pr, self.config.account, self.out)
        asked = own.asked if own else []
        body = own_body(pr, d, asked, views, self.now)
        # A comment only where the router has something to say that the status cannot hold.
        wants_comment = d.ask is not None or own is not None or d.state == "failure"
        if not live:
            return
        self.plan.append({
            "kind": "pull", "repo": pr.repo, "number": pr.number, "head": pr.head,
            "status": None if pr.status == (d.state, d.why[:140]) else [d.state, d.why[:140]],
            "ask": {"bot": d.ask.bot.key, "body": d.ask.body, "after": max((c.id for c in pr.comments), default=0)} if d.ask else None,
            "comment": {"id": own.id if own else 0, "body": body, "asked": asked}
            if wants_comment and (d.ask or own is None or own.body.strip() != body.strip()) else None})

    def _queue(self, repo: Repo) -> None:
        """A merge group is a new commit that no bot reads. It passes when every pull request
        in it passed on the very head that was queued: this one, and those ahead of it."""
        missing: list[str] = []
        for e in sorted(repo.queue, key=lambda e: e.position):
            if "success" not in (self.verdicts.get((repo.name, e.number, e.pr_head)), e.pr_state):
                missing.append(f"#{e.number}")
            state, why = ("pending", f"No bot review yet of {', '.join(missing)}") if missing else (
                "success", f"#{e.number} and all ahead of it passed on the commits that were queued")
            live = self.config.is_live(repo.name)
            self.out(f"{'' if live else '[log only] '}{repo.name} merge group of #{e.number} {e.commit[:7]}: {state}: {why}")
            if live and e.status != (state, why[:140]):
                self.plan.append({"kind": "group", "repo": repo.name, "number": e.number, "head": e.commit,
                                  "status": [state, why[:140]], "ask": None, "comment": None})


def plan(api: Api, config: Config, names: list[str], out: Callable[[str], None] = print,
         now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> tuple[int, list[dict[str, Any]], str]:
    live = "all repositories" if config.everywhere else ", ".join(sorted(config.live)) or "none"
    out(f"live: {live if config.has_token else 'none (no token)'}; bots: {', '.join(config.order)}")
    try:
        snap = Reader(api, config.owner, now).read(names)
    except ApiError as e:
        out(f"::error::Could not read GitHub: {e}")
        return 1, [], "Could not read GitHub.\n"
    p = Pass(api, config, snap, now(), out)
    p.run()
    for error in snap.errors:
        out(f"::error::{error}")
    out(f"API: {snap.requests} GraphQL requests, {snap.cost} points ({snap.remaining} left this hour), {p.compares} REST requests")
    text = ["## Review router", "", "| Pull request | Verdict | Why |", "| --- | --- | --- |"]
    text += [f"| {where} | {state} | {why.replace('|', '/')} |" for where, state, why in p.rows]
    return (1 if snap.errors else 0), p.plan, "\n".join(text) + "\n"


# --- the writes ---------------------------------------------------------------------------


STILL = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    state isDraft headRefOid
    comments(last: 30) { nodes { databaseId author { __typename login } body } }
  } }
}
"""


def _overtaken(api: Api, owner: str, op: dict[str, Any]) -> str:
    """Why the request is no longer right: a push, or somebody else's request, since the
    plan was made. The rest of the pass took a minute or so, and others post here too."""
    pr = (api.graphql(STILL, {"owner": owner, "name": op["repo"], "number": op["number"]}).get("repository") or {}).get("pullRequest")
    if not pr or pr["state"] != "OPEN" or pr["isDraft"] or pr["headRefOid"] != op["head"]:
        return "it changed since"
    for c in pr["comments"]["nodes"]:
        if (c.get("databaseId") or 0) > op["ask"]["after"] and (c.get("author") or {}).get("__typename") != "Bot":
            if any(b.trigger.search(c.get("body") or "") for b in BOTS.values()):
                return "somebody else just asked for a review"
    return ""


def act(api: Api, owner: str, ops: list[dict[str, Any]], run_url: str, out: Callable[[str], None] = print) -> int:
    failed = 0
    for op in ops:
        where, base = f"{op['repo']}#{op['number']}", f"/repos/{owner}/{op['repo']}"
        if not re.fullmatch(r"[\w.-]+", op["repo"]) or not SHA.fullmatch(op["head"]):
            raise ValueError("the plan is not one of the router's")
        try:
            comment = op["comment"]
            if op["ask"]:
                if why := _overtaken(api, owner, op):
                    out(f"{where}: no request posted: {why}")
                    continue
                posted = api.post(f"{base}/issues/{op['number']}/comments", {"body": op["ask"]["body"]}) or {}
                out(f"{where}: posted {op['ask']['body']!r}")
                asked = comment["asked"] + [{"bot": op["ask"]["bot"], "id": posted.get("id"), "head": op["head"]}]
                mark = json.dumps({"asked": asked[-20:], "head": op["head"]}, separators=(",", ":"), sort_keys=True)
                comment["body"] = MARKER.sub(lambda _: f"<!-- review-router:v1 {mark} -->", comment["body"], count=1)
            if op["status"]:
                state, why = op["status"]
                body = {"state": state, "context": CONTEXT, "description": why}
                api.post(f"{base}/statuses/{op['head']}", {**body, "target_url": run_url} if run_url else body)
                out(f"{where} {op['head'][:7]}: {CONTEXT} is {state}")
            if comment:
                if comment["id"]:
                    api.patch(f"{base}/issues/comments/{comment['id']}", {"body": comment["body"]})
                else:
                    api.post(f"{base}/issues/{op['number']}/comments", {"body": comment["body"]})
        except ApiError as e:
            failed += 1
            out(f"::error::{where}: {e}")
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    env = dict(os.environ)
    if len(argv) != 3 or argv[1] not in ("plan", "act"):
        print("usage: router.py plan|act PLAN.json")
        return 2
    token, owner = env.get("GH_TOKEN") or "", env.get("OWNER") or ""
    if argv[1] == "act":
        if not token:
            print("No token to write with: this run only logs.")
            return 0
        if not os.path.exists(argv[2]):
            print("No plan was made: nothing to write.")
            return 0
        with open(argv[2], encoding="utf-8") as f:
            return act(Http(token), owner, json.load(f), env.get("RUN_URL") or "")
    names = load_repos()
    try:
        config = Config.from_env(env, names)
        if not (token and owner and config.account):
            raise ValueError("GH_TOKEN, OWNER and REVIEW_ROUTER_ACCOUNT are needed")
    except ValueError as e:
        print(f"::error::{e}")
        return 1
    status, ops, text = plan(Http(token), config, names)
    with open(argv[2], "w", encoding="utf-8") as f:
        json.dump(ops, f)
    if path := env.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv))
