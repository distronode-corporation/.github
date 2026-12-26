"""What to do about one pull request: a verdict for its `bot-review` status, and at most
one request to one bot. No network and no clock of its own: everything comes in as data,
and the two questions that need GitHub's compare API come in as functions.

The order of the checks is the design:

1. The latest code was read by a bot, or needs no bot: success.
2. A bot is at work, or was asked and may still answer: wait. Never two at once.
3. The required CI checks are not green, or the last push is too fresh: wait.
4. Ask the first bot that can review now: the one that reviewed this pull request before,
   then the configured order. None can: wait, and say until when.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from bots import BOTS, Answer, Bot, View
from ignored import Rules
from snapshot import CONTEXT, PullRequest

OVERRIDE = "bot-review-override"
CUBIC_MAX_LINES = 3000
# After an answer that names no time, a bot is asked again for the same commit after this.
AGAIN = timedelta(hours=1)
# Checks that never hold a review back: this router's own, the bots' own, and the one that
# is red while a bot's finding is open.
NOT_CI = {CONTEXT, "review-threads", "CodeRabbit", "cubic \u00b7 AI code reviewer"}


@dataclass
class Ask:
    bot: Bot
    body: str


@dataclass
class Decision:
    state: str  # "success", "pending" or "failure"
    why: str
    ask: Ask | None = None
    log: list[str] = field(default_factory=list)  # for the run's log only
    faults: list[str] = field(default_factory=list)  # reported as errors in the log


@dataclass
class Facts:
    """Everything outside the pull request that a decision depends on."""

    now: datetime
    order: list[str]
    quiet: timedelta
    required: list[tuple[str, int | None]]
    owners: list[str]
    coderabbit_ignores: Rules
    cubic_ignores: Rules
    # When each bot can review again, and why not before. CodeRabbit's is for this author
    # and repository; the others hold everywhere.
    free_at: dict[str, tuple[datetime, str]] = field(default_factory=dict)
    # Another pull request of this author and repository that CodeRabbit is busy with.
    coderabbit_busy_with: str = ""
    in_base: Callable[[str], bool] = lambda sha: False
    same_change: Callable[[str, str], bool] = lambda old, new: False


def clock(t: datetime, now: datetime) -> str:
    text = f"{t:%H:%M} UTC"
    return text if t.date() == now.date() else f"{t.day} {t:%B %Y}, {text}"


def _soon(t: datetime, now: datetime) -> str:
    return f"{t.day} {t:%B %Y}" if t - now > timedelta(days=2) else clock(t, now)


def reader_of(pr: PullRequest, views: dict[str, View], facts: Facts) -> tuple[View, str] | None:
    """The bot that read the latest code, and the commit it read. Merges from the base
    branch are looked through, but only while they add nothing to the pull request's own
    change: a merge can carry hand-written conflict resolutions."""
    commits = {c.oid: c for c in pr.commits}
    oid = pr.head
    for _ in range(len(pr.commits) + 1):
        for v in views.values():
            if oid in v.read:
                return (v, oid) if oid == pr.head or facts.same_change(oid, pr.head) else None
        commit = commits.get(oid)
        if commit is None or len(commit.parents) < 2:
            return None
        own = [p for p in commit.parents if p in commits]
        if len(own) != 1 or not all(facts.in_base(p) for p in commit.parents if p != own[0]):
            return None
        oid = own[0]
    return None


def exempt(pr: PullRequest, facts: Facts) -> str:
    if pr.author == "dependabot" and pr.author_bot:
        own = [c for c in pr.commits if len(c.parents) < 2]
        if pr.all_commits and own and all(c.author == "dependabot" for c in own):
            return "Dependabot pull requests need no bot review"
    if pr.base == pr.default_branch and pr.head_ref.startswith("release/") and not pr.cross:
        return "a release: each change was reviewed on its own pull request"
    if pr.files and all(facts.coderabbit_ignores.skips(p) and facts.cubic_ignores.skips(p) for p, _ in pr.files):
        return "only files the review bots are set to ignore"
    return ""


def overridden(pr: PullRequest, facts: Facts, log: list[str]) -> str:
    """The code owner who put the override label on this head, or ""."""
    if OVERRIDE not in pr.labels:
        return ""
    last = max((x for x in pr.labelled if x.name == OVERRIDE), key=lambda x: x.at, default=None)
    if last is None or not last.user or last.actor.lower() not in facts.owners:
        log.append(f"{OVERRIDE} ignored: added by {last.actor if last else 'an unknown account'}, not a code owner")
        return ""
    if last.at < pr.pushed:
        log.append(f"{OVERRIDE} ignored: added before the last push")
        return ""
    return last.actor


def ci(pr: PullRequest, facts: Facts) -> str:
    """Why the CI checks do not allow a review yet, or "". Where the branch requires none
    (a release branch), every check there is has to be done and green."""
    newest: dict[tuple[str, int | None], str] = {}
    for c in sorted(pr.checks, key=lambda c: (c.at is not None, c.at or facts.now)):
        newest[(c.name, c.app)] = c.state
    if pr.base == pr.default_branch and facts.required:
        wanted = [(name, app) for name, app in facts.required if name not in NOT_CI]
        states = {name: [s for (n, a), s in newest.items() if n == name and (app is None or a == app)] for name, app in wanted}
    else:
        states = {}
        for (n, _), s in newest.items():
            if n not in NOT_CI:
                states.setdefault(n, []).append(s)
    failed = sorted(n for n, s in states.items() if "failed" in s)
    running = sorted(n for n, s in states.items() if n not in failed and (not s or "running" in s))
    if failed:
        return f"Waits for CI: {failed[0]} did not pass" + (f", and {len(failed) - 1} more" if len(failed) > 1 else "")
    if running:
        return f"Waits for CI: {running[0]}" + (f" and {len(running) - 1} more" if len(running) > 1 else "") + " not finished"
    return ""


def _cannot(bot: Bot, pr: PullRequest, facts: Facts) -> str:
    """Why this bot is never asked about this pull request as it is, or ""."""
    if bot.key == "coderabbit" and pr.files and all(facts.coderabbit_ignores.skips(p) for p, _ in pr.files):
        return "ignores every changed file"
    if bot.key == "cubic":
        lines = sum(n for p, n in pr.files if not facts.cubic_ignores.skips(p))
        if pr.files and all(facts.cubic_ignores.skips(p) for p, _ in pr.files):
            return "ignores every changed file"
        if lines > CUBIC_MAX_LINES:
            return f"is not used over {CUBIC_MAX_LINES:,} changed lines"
        if pr.author_bot:
            return "does not review a bot's pull request"
        if any(c.oid == pr.head and len(c.parents) > 1 for c in pr.commits):
            return "does not read merge commits"
    return ""


def _last_review(pr: PullRequest, v: View) -> float:
    times = [*v.read.values(), *(t for login, t in pr.reviewers if login == v.bot.login)]
    return max(t.timestamp() for t in times) if times else 0.0


def _when(bot: Bot, v: View, facts: Facts) -> tuple[datetime | None, str]:
    """When this bot can be asked (now or earlier: at once; None: no more at this commit),
    and why not before."""
    if bot.key in facts.free_at:
        return facts.free_at[bot.key]
    a: Answer | None = v.answer
    if v.tries >= bot.tries:
        return None, a.why if a else "was asked often enough"
    if a is None:
        return facts.now, ""
    # Never the same minute again, whatever time the bot named.
    return max(a.until or a.at + AGAIN, a.at + timedelta(minutes=5)), a.why


def decide(pr: PullRequest, views: dict[str, View], facts: Facts) -> Decision:
    now, log = facts.now, []
    faults = [f"{v.bot.name} {v.answer.why}" for v in views.values() if v.answer and v.answer.kind == "setup"]

    found = reader_of(pr, views, facts)
    if found:
        v, oid = found
        since = "" if oid == pr.head else f" at {oid[:7]}; only merges from {pr.base} since"
        return Decision("success", f"{v.bot.name} read {'this commit' if oid == pr.head else 'this change'}{since}")
    if why := exempt(pr, facts):
        return Decision("success", f"Exempt: {why}")
    if who := overridden(pr, facts, log):
        return Decision("success", f"Override: {OVERRIDE} added by {who}", log=log)

    # Every bot, also one that is not in the order: a person may have asked it.
    for v in views.values():
        if v.busy_since:
            return Decision("pending", f"{v.bot.name} is reviewing (since {clock(v.busy_since, now)})", log=log, faults=faults)
        if v.waiting:
            return Decision("pending", f"Asked {v.bot.name} at {clock(v.asked[-1].created, now)}", log=log, faults=faults)
    if pr.in_queue:
        return Decision("pending", "In the merge queue without a bot review of its latest commit", log=log, faults=faults)
    if why := ci(pr, facts):
        return Decision("pending", why, log=log, faults=faults)
    settled = max(pr.pushed, pr.ready) + facts.quiet
    if now < settled:
        return Decision("pending", f"Waits until {clock(settled, now)} for more pushes", log=log, faults=faults)

    order = [BOTS[k] for k in facts.order]
    known = [b for b in order if views[b.key].known]
    if known:  # the one that reviewed it last goes first: it asks for new commits only
        last = max(known, key=lambda b: _last_review(pr, views[b.key]))
        order = [last] + [b for b in order if b is not last]
    if not pr.trusted:
        order = [b for b in order if b.key == "coderabbit"]
    no: list[str] = []
    later: list[tuple[datetime, Bot]] = []
    for bot in order:
        v = views[bot.key]
        if why := _cannot(bot, pr, facts):
            no.append(f"{bot.name} {why}")
            continue
        at, why = _when(bot, v, facts)
        if at is None:
            no.append(f"{bot.name} {why} ({v.tries} tries)")
        elif at > now:
            no.append(f"{bot.name} {why}")
            later.append((at, bot))
        elif bot.key == "coderabbit" and facts.coderabbit_busy_with:
            return Decision("pending", f"Next in line for CodeRabbit, after {facts.coderabbit_busy_with}", log=log + no, faults=faults)
        else:
            # New commits only, if what it read is still here and that was not tried yet.
            body = bot.more if v.read and not v.tries else bot.full
            return Decision("pending", f"Asked {bot.name} at {clock(now, now)}", ask=Ask(bot, body), log=log + no, faults=faults)
    if later:
        at, bot = min(later, key=lambda x: x[0])
        return Decision("pending", f"No review bot is free. {bot.name} is asked again after {_soon(at, now)}", log=log + no, faults=faults)
    return Decision("failure", "No review bot will read this commit. A code owner can add " + OVERRIDE, log=log + no, faults=faults)
