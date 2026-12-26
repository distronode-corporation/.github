#!/usr/bin/env python3
"""The review router: exactly one AI review of each pull request's latest code.

    python3 router.py plan PLAN.json    read GitHub, decide, log, write the plan
    python3 router.py act PLAN.json     carry the plan out

Called every few minutes by `.github/workflows/review-router.yml`. The two halves are two
steps because they hold two tokens: `plan` reads public data with the job's own token, and
only `act` ever sees the token that can write (GH_TOKEN; empty: nothing is written). For
last looks, before a request and before a success, `act` reads with the job's token too
(READ_TOKEN).

    REVIEW_ROUTER_LIVE            repositories it may act on, comma-separated, or `all`.
                                  Empty, the default: it logs what it would do.
    REVIEW_ROUTER_BOTS            the bots to use, in order (default: coderabbit,cubic,codex)
    REVIEW_ROUTER_QUIET_MINUTES   how long a head must stand before a review (default: 5)
    REVIEW_ROUTER_ACCOUNT         the login the requests are posted from
    GITHUB_RUN_NUMBER             whose turn it is, when there are more than one run reads
    DRY_RUN                       `true`: this run acts on nothing, whatever the above says

It never approves, merges, pushes, labels or resolves a thread. Its only writes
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
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import quote

# `python3 -I` leaves the script's own directory out of the path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bots
from bots import BOTS, View
from decide import Decision, Facts, clock, decide
from github import Api, ApiError, Http
from merges import Merges, Unknown
from snapshot import (CODERABBIT, COMMENT_FIELDS, CONTEXT, CUBIC, EDITORS, ORIGINS, RUN_FIELDS, Origin, PullRequest, Reader, Repo, Review,
                      Snapshot, choose, parse_comments, parse_origins, parse_runs, plain, stamp, when, with_same_head)

# Requests per pass, in the live repositories; the rest wait for the next one.
MAX_ASKS = 6
# Each takes a second or two. The job has 5 minutes.
SECOND_LOOKS = timedelta(minutes=2)
UNREAD = "Could not be read: the next run decides"
# The write token's end: an error, so the run is red, while there is still a week to renew it.
EXPIRY_WARNING, EXPIRY_ERROR = timedelta(days=14), timedelta(days=7)
# What the plan hands to `act` of its environment, for the same decisions again.
SETTINGS = ("OWNER", "HAS_TOKEN", "DRY_RUN", "REVIEW_ROUTER_LIVE", "REVIEW_ROUTER_BOTS", "REVIEW_ROUTER_QUIET_MINUTES",
            "REVIEW_ROUTER_PATIENCE_MINUTES", "REVIEW_ROUTER_LARGE_LINES", "REVIEW_ROUTER_ACCOUNT")
MARKER = re.compile(r"<!-- review-router:v1 (\{[^\n]*?\}) -->")
SHA = re.compile(r"[0-9a-f]{40}")


@dataclass
class Config:
    owner: str
    live: set[str]
    everywhere: bool
    order: list[str]
    quiet: timedelta
    patience: timedelta
    large: int
    account: str
    has_token: bool

    @classmethod
    def from_env(cls, env: dict[str, str], repos: list[str]) -> "Config":
        def names(key: str, default: str = "") -> list[str]:
            return [x.strip() for x in (env.get(key) or default).split(",") if x.strip()]

        live = names("REVIEW_ROUTER_LIVE")
        if env.get("REVIEW_ROUTER_LIVE") and not live:  # the run would be named "live" and do nothing
            raise ValueError("REVIEW_ROUTER_LIVE is set and names no repository; delete the variable to switch the router off")
        unknown = [x for x in live if x != "all" and x not in repos]
        if unknown:
            raise ValueError(f"REVIEW_ROUTER_LIVE names {', '.join(unknown)}, not in repos.txt")
        if "all" in live and len(live) > 1:
            raise ValueError("REVIEW_ROUTER_LIVE is either `all` or a list of repositories")
        order = list(dict.fromkeys(names("REVIEW_ROUTER_BOTS", ",".join(BOTS))))
        if bad := [x for x in order if x not in BOTS]:
            raise ValueError(f"REVIEW_ROUTER_BOTS names {', '.join(bad)}; known: {', '.join(BOTS)}")

        def minutes(key: str, default: str) -> timedelta:
            text = env.get(key) or default
            if not re.fullmatch(r"[0-9]{1,3}", text) or int(text) > 120:
                raise ValueError(f"{key} is a number of minutes, at most 120")
            return timedelta(minutes=int(text))

        large = env.get("REVIEW_ROUTER_LARGE_LINES") or "1000"
        if not re.fullmatch(r"[0-9]{1,6}", large):
            raise ValueError("REVIEW_ROUTER_LARGE_LINES is a number of lines, or 0 for no such rule")
        if (env.get("DRY_RUN") or "").lower() == "true":
            live = []
        return cls(owner=env.get("OWNER") or "", live=set(live), everywhere=live == ["all"], order=order,
                   quiet=minutes("REVIEW_ROUTER_QUIET_MINUTES", "5"), patience=minutes("REVIEW_ROUTER_PATIENCE_MINUTES", "0"), large=int(large),
                   account=env.get("REVIEW_ROUTER_ACCOUNT") or "",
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

    People and other tools post from the same account, so the comment is a record and not
    evidence. A request listed there counts when the request itself is on the pull request:
    same comment, same account, same bot. Nothing else in the marker is read, and no
    verdict is ever taken from it."""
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
            if request and BOTS[claim["bot"]].asked_in(request.body) and SHA.fullmatch(str(claim.get("head"))):
                own.asked.append({"bot": claim["bot"], "id": claim["id"], "head": claim["head"]})
            else:
                out(f"{pr.where}: the router's comment lists a request to {claim['bot']} that is not there; ignored")
        return own
    return None


def own_body(pr: PullRequest, d: Decision, asked: list[dict[str, Any]], views: dict[str, View], now: datetime) -> str:
    """The comment's text. Names no bot with an at sign, which would ask it for a review."""
    mark = json.dumps({"asked": asked[-20:], "head": pr.head}, separators=(",", ":"), sort_keys=True)
    lines = [f"<!-- review-router:v1 {mark} -->", "**Review router**: one AI review bot reads the latest commit of this pull request.", "",
             f"`{pr.head[:7]}`: {d.said}."]
    said = [f"- {v.bot.name} {v.answer.why} ({clock(v.answer.at, now)})" for v in views.values() if v.answer and v.answer.at >= pr.pushed]
    if said and d.state != "success":
        lines += ["", *said]
    return "\n".join(lines) + "\n"


# --- one pass -----------------------------------------------------------------------------


PIN = re.compile(r"( *(?:- )?uses: distronode-corporation/\.github/\.github/workflows/public-hygiene\.yml@)([0-9a-f]{40})(?: +#[ \w.+-]*)?")


def bump(files: list[dict[str, Any]]) -> tuple[str, str] | None:
    """The old and the new commit, if the whole change is one `uses:` line of the text check
    with another commit in it. Read from the changed lines themselves."""
    if len(files) != 1 or files[0].get("status") != "modified" or files[0].get("previous_filename"):
        return None
    lines = [x for x in (files[0].get("patch") or "").split("\n") if x[:1] in ("+", "-")]
    if [x[0] for x in lines] != ["-", "+"]:
        return None
    old, new = (PIN.fullmatch(x[1:]) for x in lines)
    return (old[2], new[2]) if old and new and old[1] == new[1] else None


class Pass:
    def __init__(self, api: Api, config: Config, snap: Snapshot, now: datetime, git: Merges, out: Callable[[str], None] = print,
                 may_ask: bool = True) -> None:
        self.api, self.config, self.snap, self.now, self.git, self.out, self.may_ask = api, config, snap, now, git, out, may_ask
        self.plan: list[dict[str, Any]] = []
        self.rows: list[tuple[str, str, str]] = []
        self.decided: dict[tuple[str, int], tuple[PullRequest, Decision, dict[str, Any] | None]] = {}
        self.asks = 0
        self.compares = 0
        self.compared: dict[str, dict[str, Any]] = {}

    def _compare(self, repo: str, base: str, sha: str, size: int) -> dict[str, Any]:
        path = f"/repos/{self.config.owner}/{repo}/compare/{quote(base)}...{sha}?per_page={size}"
        if path not in self.compared:
            self.compares += 1
            self.compared[path] = self.api.get(path) or {}
        return self.compared[path]

    def _only_a_bump(self, pr: PullRequest) -> bool:
        """Whether the pin moves forward along this repository's own default branch."""
        home = next((r.default_branch for r in self.snap.repos if r.name == ".github"), "")
        try:
            pins = bump(self._compare(pr.repo, pr.base, pr.head, 100).get("files") or [])
            return bool(home and pins) and (
                self._compare(".github", home, pins[1], 1).get("status") in ("behind", "identical")
                and self._compare(".github", pins[0], pins[1], 1).get("status") == "ahead")
        except ApiError as e:
            self.out(f"{pr.where}: the new version could not be checked ({plain(str(e))}), so it is reviewed")
            return False

    def _ask(self, query: str, **variables: Any) -> dict[str, Any]:
        data = self.api.graphql(query, variables)
        self.snap.requests += 1
        self.snap.cost += (data.get("rateLimit") or {}).get("cost") or 0
        return data

    def _origins(self, pr: PullRequest) -> list[Origin]:
        data = self._ask(ORIGINS, owner=self.config.owner, name=pr.repo, number=pr.number)

        def history(sha: str, page: int) -> list[dict[str, Any]]:
            self.compares += 1
            path = f"/repos/{self.config.owner}/{pr.repo}/commits/{sha}/statuses?per_page=100&page={page}"
            return self.api.get(path) or []
        return parse_origins(data["repository"]["pullRequest"], pr.head, self.config.account, history)

    def _editors(self, review: Review) -> list[str] | None:
        edits = (self._ask(EDITORS, id=review.id).get("node") or {}).get("userContentEdits") or {}
        nodes = edits.get("nodes") or []
        return [((n or {}).get("editor") or {}).get("login") or "" for n in nodes] if edits.get("totalCount") == len(nodes) else None

    def _merge_changes(self, pr: PullRequest, sha: str) -> list[str] | None:
        why = ""
        for _ in range(2):  # the network, mostly
            try:
                return self.git.changed(pr.repo, sha)
            except Unknown as e:
                why = str(e)
        self.out(f"{pr.where}: the merge {sha[:7]} could not be looked at ({plain(why)}), so it counts as new code")
        return None

    def _facts(self, repo: Repo, pr: PullRequest, common: dict[str, Any]) -> Facts:
        def in_base(sha: str) -> bool:
            return self._compare(repo.name, pr.base, sha, 1).get("ahead_by") == 0

        free = dict(common["free_at"])
        if (pr.repo, pr.author) in common["coderabbit"] and "coderabbit" not in free:
            free["coderabbit"] = (common["coderabbit"][(pr.repo, pr.author)], "is out of reviews")
        busy = common["busy"].get((pr.repo, pr.author), "")
        return Facts(now=self.now, order=self.config.order, quiet=self.config.quiet, patience=self.config.patience, required=repo.required,
                     owners=repo.owners or self.snap.default_owners, coderabbit_ignores=repo.coderabbit_ignores,
                     cubic_ignores=self.snap.cubic_ignores, free_at=free,
                     coderabbit_busy_with=busy if busy != pr.where else "", in_base=in_base,
                     merge_changes=lambda sha: self._merge_changes(pr, sha), editors=self._editors,
                     origins=lambda: self._origins(pr), only_a_bump=lambda: self._only_a_bump(pr), large=self.config.large)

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
        return {"free_at": free, "coderabbit": bots.coderabbit_free_at(prs, now), "busy": busy,
                "sent": bots.coderabbit_messages(prs, account, now)}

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
            self._statuses(repo)
            self._queue(repo)

    def _one(self, repo: Repo, pr: PullRequest, views: dict[str, View], common: dict[str, Any]) -> None:
        d = decide(pr, views, self._facts(repo, pr, common))
        live = self.config.is_live(pr.repo)
        if d.ask and not self.may_ask:
            d = Decision("pending", "A second look was not sure: the next run decides", log=d.log)
        elif d.ask and live and self.asks >= MAX_ASKS:
            d = Decision("pending", "Waits for the next pass: enough requests in this one", log=d.log)
        if d.ask and live:  # where the router only logs, no request takes a turn
            self.asks += 1
            if d.ask.bot.key == "coderabbit":
                common["busy"][(pr.repo, pr.author)] = pr.where
                common["sent"].append(self.now)
                if until := bots.messages_full_until(common["sent"]):
                    common["free_at"]["coderabbit"] = (until, "takes no more messages this hour")
        self.decided[(pr.repo, pr.number)] = (pr, d, None)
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
        op = {
            "kind": "pull", "repo": pr.repo, "number": pr.number, "head": pr.head, "status": None,
            "ask": {"bot": d.ask.bot.key, "body": d.ask.body, "after": max((c.id for c in pr.comments), default=0), "account": self.config.account,
                    "base": pr.base, "signs": {k: max(v.signs).isoformat() for k, v in views.items() if v.signs},
                    "runs": {k: bots.run_ids(pr.runs.get(v.bot.login, []), pr.head) for k, v in views.items()}} if d.ask else None,
            "comment": {"id": own.id if own else 0, "body": body, "asked": asked}
            if wants_comment and (d.ask or own is None or own.body.strip() != body.strip()) else None}
        self.plan.append(op)
        self.decided[(pr.repo, pr.number)] = (pr, d, op)

    def _statuses(self, repo: Repo) -> None:
        """One status per commit, which is what a status belongs to: success when every open
        pull request with that head has it, or else what one of the others waits for."""
        mine = [self.decided[(repo.name, n)] for n in repo.wanted if (repo.name, n) in self.decided]
        unread = {head: n for n, head in repo.heads.items() if (repo.name, n) not in self.decided}
        for head in dict.fromkeys(pr.head for pr, _, _ in mine):
            same = sorted((x for x in mine if x[0].head == head), key=lambda x: (x[1].state == "success", x[0].number))
            pr, d, op = same[0]
            state, why = d.state, d.why
            if state != "success" and len(same) > 1:
                why = plain(f"#{pr.number}, with the same commit: {why}", 140)
            elif state == "success" and head in unread:
                state, why = "pending", f"#{unread[head]}, with the same commit, could not be read"
            if (state, why) != (d.state, d.why):
                self.out(f"    {repo.name} {head[:7]}: {state}: {why}")
            names = stamp((x.number, x.base) for x, _, _ in same) if state == "success" else ""
            if op and (pr.status != (state, why) or (names and pr.status_for != names)):
                op["status"], op["for"] = [state, why], names
        for head, number in unread.items():
            if number in repo.wanted and all(pr.head != head for pr, _, _ in mine):
                self.out(f"    {repo.name}#{number} {head[:7]}: pending: {UNREAD}")
                if self.config.is_live(repo.name):  # an earlier success may no longer hold
                    self.plan.append({"kind": "pull", "repo": repo.name, "number": number, "head": head,
                                      "status": ["pending", UNREAD], "ask": None, "comment": None})

    def _queue(self, repo: Repo) -> None:
        """A merge group is a new commit that no bot reads. It passes when every pull request
        in it, this one and those ahead of it, passes now on the very head that was queued."""
        missing: list[str] = []
        for e in sorted(repo.queue, key=lambda e: e.position):
            pr, d, _ = self.decided.get((repo.name, e.number), (None, None, None))
            if repo.incomplete_from is not None and e.position >= repo.incomplete_from and not missing:
                missing.append("an unread queue entry")
            if not (pr and d and pr.head == e.pr_head and d.state == "success"):
                missing.append(f"#{e.number}")
            state, why = ("pending", f"No bot review yet of {', '.join(missing)}") if missing else (
                "success", f"#{e.number} and all ahead of it passed on the commits that were queued")
            live = self.config.is_live(repo.name)
            self.out(f"{'' if live else '[log only] '}{repo.name} merge group of #{e.number} {e.commit[:7]}: {state}: {why}")
            if live and e.status != (state, why[:140]):
                self.plan.append({"kind": "group", "repo": repo.name, "number": e.number, "head": e.commit,
                                  "status": [state, why[:140]], "ask": None, "comment": None})


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def plan(api: Api, config: Config, names: list[str], git: Merges, run: int = 0, out: Callable[[str], None] = print,
         now: Callable[[], datetime] = utcnow) -> tuple[int, list[dict[str, Any]], str]:
    live = "all repositories" if config.everywhere else ", ".join(sorted(config.live)) or "none"
    out(f"live: {live if config.has_token else 'none (no token)'}; bots: {', '.join(config.order)}")
    try:
        snap = Reader(api, config.owner, now).read(names, lambda s: choose(s, run))
    except ApiError as e:
        out(f"::error::Could not read GitHub: {e}")
        return 1, [], "Could not read GitHub.\n"
    if snap.waiting:
        out(f"{snap.waiting} open pull requests wait for a later run, at most {snap.turns} from now; they keep the status they have")
    p = Pass(api, config, snap, now(), git, out)
    try:
        p.run()
    finally:
        git.close()
    for error in snap.errors:
        out(f"::error::{plain(error)}")
    out(f"API: {snap.requests} GraphQL requests, {snap.cost} points ({snap.remaining} left this hour), {p.compares} REST requests; "
        f"{len(git.known)} merges looked at in {git.spent:.0f} s")
    text = ["## Review router", "", "| Pull request | Verdict | Why |", "| --- | --- | --- |"]
    text += [f"| {where} | {state} | {why} |" for where, state, why in p.rows]
    return (1 if snap.errors else 0), p.plan, "\n".join(text) + "\n"


# --- the writes ---------------------------------------------------------------------------


STILL = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    state isDraft headRefOid baseRefName
    comments(last: 100) { COMMENTS }
    commits(last: 1) { nodes { commit { oid
      coderabbit: checkSuites(first: 1, filterBy: {appId: 347564}) { RUNS }
      cubic: checkSuites(first: 1, filterBy: {appId: 1082092}) { RUNS }
    } } }
  } }
}
""".replace("COMMENTS", COMMENT_FIELDS).replace("RUNS", RUN_FIELDS)


def _overtaken(api: Api, owner: str, op: dict[str, Any]) -> str:
    """Why the request is no longer right: a push, another base branch, somebody
    else's request, or a bot that was seen since the plan was made: its check run came,
    began or ended, or it wrote. The rest of the pass took a minute or so, and others post here too."""
    pr = (api.graphql(STILL, {"owner": owner, "name": op["repo"], "number": op["number"]}).get("repository") or {}).get("pullRequest")
    if not pr or pr["state"] != "OPEN" or pr["isDraft"] or (pr["headRefOid"], pr["baseRefName"]) != (op["head"], op["ask"]["base"]):
        return "it changed since"
    comments = parse_comments(pr["comments"]["nodes"])
    for c in comments:
        if c.id > op["ask"]["after"] and bots.may_ask(c, op["ask"]["account"]) and any(b.asked_in(c.body) for b in BOTS.values()):
            return "somebody else just asked for a review"
    head = next((c["commit"] for c in pr["commits"]["nodes"] if c["commit"]["oid"] == op["head"]), {})
    runs = {CODERABBIT: parse_runs(op["head"], head.get("coderabbit")), CUBIC: parse_runs(op["head"], head.get("cubic"))}
    for b in BOTS.values():
        mine = runs.get(b.login, [])
        seen, known = bots.signs(b.login, mine, comments), when(op["ask"]["signs"].get(b.key))
        if (seen and (known is None or max(seen) > known)) or set(bots.run_ids(mine, op["head"])) - set(op["ask"]["runs"].get(b.key, [])):
            return f"{b.name} was active since the plan"
    return ""


def expiry(api: Api, owner: str, now: datetime, out: Callable[[str], None] = print) -> int:
    """1 when the write token has a week or less to live, or none left. Without it no pull
    request gets a new `bot-review`, so this has to be loud while there is time."""
    try:
        text = api.expires(f"/repos/{owner}/.github")
    except ApiError as e:
        out(f"::error::The write token does not work: {e}")
        return 1
    if not text:
        out("The write token names no end date")
        return 0
    try:
        end = datetime.fromisoformat(re.sub(r" UTC$", "+00:00", text.strip()).replace(" +", "+").replace(" -", "-"))
        end = end if end.tzinfo else end.replace(tzinfo=timezone.utc)
    except ValueError:
        out("::error::The write token's end date cannot be read: the router cannot warn before it ends")
        return 1
    left = end - now
    if left <= EXPIRY_WARNING:
        level = "error" if left <= EXPIRY_ERROR else "warning"
        out(f"::{level}::The write token ends on {end.day} {end:%B %Y}: renew it, or bot-review stops and nothing can merge")
    return 1 if left <= EXPIRY_ERROR else 0


def _request(api: Api, read: Api, owner: str, op: dict[str, Any], out: Callable[[str], None]) -> tuple[str, int]:
    """Asks the bot, unless that is no longer right. Returns why it did not, and 1 for a fault."""
    where, comment = f"{op['repo']}#{op['number']}", op["comment"]
    try:
        if why := _overtaken(read, owner, op):
            out(f"{where}: no request posted: {why}")
            return why, 0
        posted = api.post(f"/repos/{owner}/{op['repo']}/issues/{op['number']}/comments", {"body": op["ask"]["body"]}) or {}
    except ApiError as e:
        out(f"::error::{where}: {e}")
        return "GitHub gave an error", 1
    out(f"{where}: posted {op['ask']['body']!r}")
    asked = comment["asked"] + [{"bot": op["ask"]["bot"], "id": posted.get("id"), "head": op["head"]}]
    mark = json.dumps({"asked": asked[-20:], "head": op["head"]}, separators=(",", ":"), sort_keys=True)
    comment["body"] = MARKER.sub(lambda _: f"<!-- review-router:v1 {mark} -->", comment["body"], count=1)
    return "", 0


def _shown(read: Api, path: str) -> list[str] | None:
    """The `bot-review` status a commit has now; None when there is none, or it cannot be read."""
    try:
        found = (read.get(path) or {}).get("statuses") or []
    except ApiError:
        return None
    return next(([x["state"], x.get("description") or ""] for x in found if x["context"] == CONTEXT), None)


def _carry_out(api: Api, read: Api, owner: str, op: dict[str, Any], run_url: str, out: Callable[[str], None]) -> int:
    where, base = f"{op['repo']}#{op['number']}", f"/repos/{owner}/{op['repo']}"
    status, comment, failed = op["status"], op["comment"], 0
    if op["ask"]:
        no, failed = _request(api, read, owner, op, out)
        if no:  # the status is written all the same: an earlier success must not stay
            status, comment = status and ["pending", plain(f"No request posted: {no}", 140)], None
    # These two come back in every run while the fault lasts, and GitHub takes 1,000 statuses
    # per commit: after that not even a success. What cannot be read is written.
    if status and (status[1] == UNREAD or status[1].startswith("No request posted: ")):
        if _shown(read, f"{base}/commits/{op['head']}/status?per_page=100") == status:
            status = None
    try:
        if status:
            state, why = status
            body = {"state": state, "context": CONTEXT, "description": why}
            link = f"{run_url}#{op['for']}" if state == "success" and op.get("for") else run_url
            api.post(f"{base}/statuses/{op['head']}", {**body, "target_url": link} if run_url else body)
            out(f"{where} {op['head'][:7]}: {CONTEXT} is {state}")
        if comment:
            if comment["id"]:
                api.patch(f"{base}/issues/comments/{comment['id']}", {"body": comment["body"]})
            else:
                api.post(f"{base}/issues/{op['number']}/comments", {"body": comment["body"]})
    except ApiError as e:
        out(f"::error::{where}: {e}")
        return 1
    return failed


def _again(read: Api, config: Config, op: dict[str, Any], git: Merges, out: Callable[[str], None],
           now: Callable[[], datetime]) -> tuple[int, list[dict[str, Any]]]:
    """What a fresh pass makes of one commit that passed in the plan. It reads its pull
    request, the others with the same head, and for a merge group the queue up to it. It is
    the same code as the plan's, and asks no bot. What cannot be read again is pending."""
    repo, number, head, group = op["repo"], op["number"], op["head"], op["kind"] == "group"
    unsure = [{**op, "status": ["pending", UNREAD], "comment": None}]

    def pick(snap: Snapshot) -> None:
        for r in snap.repos:
            last = max((e.position for e in r.queue if group and r.name == repo and e.commit == head), default=None)
            r.queue = [e for e in r.queue if last is not None and e.position <= last]
            if r.name == repo:
                if group:
                    r.wanted = with_same_head(r, {e.number for e in r.queue})
                else:
                    # The PR selected to publish a shared status may have closed or moved.
                    r.wanted = [n for n, sha in r.heads.items() if sha == head]

    def say(line: str) -> None:
        out(line if line.startswith("::") else f"    second look: {line.strip()}")

    try:
        snap = Reader(read, config.owner, now).read(list(dict.fromkeys([repo, ".github"])), pick)  # .github: its default branch, for `_only_a_bump`
    except ApiError as e:
        out(f"::error::{repo}#{number}: no success written, it could not be read again: {e}")
        return 1, unsure
    p = Pass(read, config, snap, now(), git, say, may_ask=False)
    p.run()
    for error in snap.errors:
        out(f"::error::{plain(error)}")
    ops = [x if group or x["number"] == number else {**x, "comment": None} for x in p.plan if x["head"] == head]
    found = next((r for r in snap.repos if r.name == repo), None)
    if found is None:
        ops = unsure
    if not any(x["status"] and x["status"][0] == "success" for x in ops):
        out(f"{repo}#{number} {head[:7]}: no success written: the second look did not find one to write")
    return (1 if snap.errors else 0), ops


def act(api: Api, read: Api, made: dict[str, Any], run_url: str, out: Callable[[str], None] = print,
        now: Callable[[], datetime] = utcnow) -> int:
    """Carries a plan out. A success comes last, and only as a second look finds it, one at a
    time: what it rests on can be taken back at any time. `api` only writes, `read` only reads."""
    ops, config = made["ops"], Config.from_env(made["env"], made["repos"])
    if not all(re.fullmatch(r"[\w.-]+", op["repo"]) and ".." not in op["repo"] and SHA.fullmatch(op["head"]) for op in ops):
        raise ValueError("the plan is not one of the router's")
    failed, passed = 0, []  # type: tuple[int, list[dict[str, Any]]]
    for op in ops:
        if op["status"] and op["status"][0] == "success":
            passed.append(op)
        else:
            failed += _carry_out(api, read, config.owner, op, run_url, out)
    # What the plan found out about merges, and no time for more.
    git = Merges("", {(repo, commit): files for repo, commit, files in made["merges"]}, seconds=0)
    passed.sort(key=lambda op: op["kind"] != "group")  # those are what somebody waits for
    start = now()
    for i, op in enumerate(passed):
        if now() - start > SECOND_LOOKS:
            out(f"{len(passed) - i} successes wait for the next run: no time for more second looks")
            break
        bad, fresh = _again(read, config, op, git, out, now)
        failed += bad + sum(_carry_out(api, read, config.owner, x, run_url, out) for x in fresh)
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
            made = json.load(f)
        api = Http(token)
        # The writes first: a token about to end still works today.
        return max(act(api, Http(env.get("READ_TOKEN") or token), made, env.get("RUN_URL") or ""), expiry(api, owner, utcnow()))
    names = load_repos()
    try:
        config = Config.from_env(env, names)
        if not (token and owner and config.account):
            raise ValueError("GH_TOKEN, OWNER and REVIEW_ROUTER_ACCOUNT are needed")
    except ValueError as e:
        print(f"::error::{e}")
        return 1
    git = Merges(f"https://github.com/{config.owner}")
    run = env.get("GITHUB_RUN_NUMBER") or ""
    status, ops, text = plan(Http(token), config, names, git, int(run) if run.isdecimal() else 0)
    with open(argv[2], "w", encoding="utf-8") as f:
        json.dump({"env": {k: env.get(k) or "" for k in SETTINGS}, "repos": names, "ops": ops,
                   "merges": [[repo, commit, files] for (repo, commit), files in git.known.items()]}, f)
    if path := env.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv))
