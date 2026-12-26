"""What to do about one pull request: a verdict for its `bot-review` status, and at most
one request to one bot. No network and no clock of its own: everything comes in as data,
and what has to be asked of GitHub or git comes in as functions.

The order of the checks is the design:

1. The latest code was read by a bot, or needs no bot: success.
2. A bot is at work, or was asked and may still answer: wait. Never two at once.
3. The required CI checks are not green, or the last push is too fresh: wait.
4. Ask the first bot that can review now: the one that reviewed this pull request before,
   then the configured order. None can: wait, and say until when.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from bots import BOTS, Answer, Bot, View
from ignored import Rules
from snapshot import CONTEXT, Commit, Origin, PullRequest, Review, plain

OVERRIDE = "bot-review-override"
# The first line of a review that is not blank, and nothing else on it.
OVERRIDE_LINE = re.compile(rf"(?:[ \t\r]*\n)*{OVERRIDE}[ \t\r]*(?:\n|\Z)")
CUBIC_MAX_LINES = 3000
# The two files a version bump of the organization's text check changes, one line of one.
BUMPED = (".github/workflows/public-hygiene.yml", ".github/workflows/public-text.yml")
# After an answer that names no time, a bot is asked again for the same commit after this.
AGAIN = timedelta(hours=1)
# A merge may differ from git's own in this file: its headings move with every merge.
CHANGELOG = "CHANGELOG.md"
# Merges looked through on one pull request; each costs a request to GitHub and some git.
MAX_MERGES = 5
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
    said: str = ""  # for the comment, where `why` names something the author named

    def __post_init__(self) -> None:
        """The one place where outside text becomes the router's own words."""
        self.why, self.said = plain(self.why, 140), plain(self.said or self.why, 140)
        self.log, self.faults = [plain(x) for x in self.log], [plain(x) for x in self.faults]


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
    # How long a bot that is out of reviews is waited for, rather than asking a later one.
    patience: timedelta = timedelta(0)
    # Another pull request of this author and repository that CodeRabbit is busy with.
    coderabbit_busy_with: str = ""
    in_base: Callable[[str], bool] = lambda sha: False
    # The files in which a merge commit is not the merge git makes by itself; None: unknown.
    merge_changes: Callable[[str], list[str] | None] = lambda sha: None
    # Everyone who edited a review; None: unknown.
    editors: Callable[[Review], list[str] | None] = lambda review: None
    # A pull request with more changed lines than this is Codex's alone; 0: no such rule.
    large: int = 0
    # Whether the one changed line only moves the pin of a workflow of ours forward.
    only_a_bump: Callable[[], bool] = lambda: False
    # Where the commits of this (release) pull request came from; empty when unknown.
    origins: Callable[[], list[Origin]] = lambda: []


def clock(t: datetime, now: datetime) -> str:
    text = f"{t:%H:%M} UTC"
    return text if t.date() == now.date() else f"{t.day} {t:%B %Y}, {text}"


def _soon(t: datetime, now: datetime) -> str:
    return f"{t.day} {t:%B %Y}" if t - now > timedelta(days=2) else clock(t, now)


def _merged_into(commit: Commit, inside: set[str], facts: Facts) -> str:
    """The pull request's own parent of a merge commit whose other parent is in the base
    branch; "" for any other commit."""
    own = [p for p in commit.parents if p in inside]
    if len(commit.parents) != 2 or len(own) != 1 or not all(facts.in_base(p) for p in commit.parents if p != own[0]):
        return ""
    return own[0]


def _adds_nothing(merges: list[Commit], facts: Facts) -> bool:
    """Whether each of these is the merge git makes by itself, but for files no bot reads
    and the changelog."""
    def fine(path: str) -> bool:
        return path == CHANGELOG or (facts.coderabbit_ignores.skips(path) and facts.cubic_ignores.skips(path))

    return all((changed := facts.merge_changes(c.oid)) is not None and all(fine(p) for p in changed) for c in merges)


def _only_bring_in_the_base(merges: list[Commit], inside: set[str], facts: Facts) -> bool:
    return len(merges) <= MAX_MERGES and all(_merged_into(c, inside, facts) for c in merges) and _adds_nothing(merges, facts)


def reader_of(pr: PullRequest, views: dict[str, View], facts: Facts) -> tuple[View, str] | None:
    """The bot that read the latest code, and the commit it read. Merges from the base
    branch are looked through, but only while they add nothing of their own."""
    commits = {c.oid: c for c in pr.commits}
    oid, since = pr.head, []  # type: tuple[str, list[Commit]]
    while True:
        for v in views.values():
            if oid in v.read:
                return (v, oid) if _adds_nothing(since, facts) else None
        own = _merged_into(commits[oid], set(commits), facts) if oid in commits and len(since) < MAX_MERGES else ""
        if not own:
            return None
        since.append(commits[oid])
        oid = own


def _reviewed_before(pr: PullRequest, facts: Facts) -> bool:
    """Whether every commit of a release is the merge of another pull request that passed
    on its own head, or a merge that only brings in the base branch."""
    origins = facts.origins()
    rest = [o.commit for o in origins if not any(n != pr.number for n in o.reviewed_in)]
    return bool(origins) and _only_bring_in_the_base(rest, {o.commit.oid for o in origins}, facts)


def exempt(pr: PullRequest, facts: Facts) -> str:
    if pr.author == "dependabot" and pr.author_bot:
        own = [c for c in pr.commits if len(c.parents) < 2]
        if (pr.all_commits and own and all(c.author == "dependabot" and c.signed for c in own)
                and _only_bring_in_the_base([c for c in pr.commits if len(c.parents) > 1], {c.oid for c in pr.commits}, facts)):
            return "Dependabot pull requests need no bot review"
    if pr.base == pr.default_branch and pr.head_ref.startswith("release/") and not pr.cross and _reviewed_before(pr, facts):
        return "a release: each commit passed bot-review on its own pull request"
    if pr.files and not pr.renamed and all(facts.coderabbit_ignores.skips(p) and facts.cubic_ignores.skips(p) for p, _ in pr.files):
        return "only files the review bots are set to ignore"
    if len(pr.files) == 1 and pr.files[0][0] in BUMPED and pr.files[0][1] == 2 and pr.trusted and facts.only_a_bump():
        return "only a new version of our own text check"
    return ""


def overridden(pr: PullRequest, facts: Facts, log: list[str]) -> str:
    """The code owner who reviewed this very head with the override as the first line, or "".
    GitHub records the commit a review was submitted on."""
    ignored = ""
    for x in sorted(pr.reviews, key=lambda x: x.at, reverse=True):
        if x.state not in ("APPROVED", "COMMENTED") or x.commit != pr.head or OVERRIDE not in x.body:
            continue
        if x.author.lower() not in facts.owners:
            why = "is not a code owner"
        elif not OVERRIDE_LINE.match(x.body):
            why = "wrote it where it is not the first line of the review"
        elif pr.base_since and x.at <= pr.base_since:
            why = "wrote it before the base branch changed"
        elif x.edited and set(facts.editors(x) or [""]) != {x.author}:
            why = "is not the only one who edited it"
        else:
            return x.author
        ignored = ignored or f"{OVERRIDE} ignored: {x.author} {why}"
    if ignored:
        log.append(ignored)
    return ""


def ci(pr: PullRequest, facts: Facts) -> str:
    """Why the CI checks do not allow a review yet, or "". Where the branch requires none
    (a release branch), every check there is has to be done and green. Of a commit status
    GitHub does not say which app set it, so it stands for a check of an app that has no
    check run of that name."""
    newest: dict[tuple[str, int | None], str] = {}
    # One that runs and names no time yet was made last.
    for c in sorted(pr.checks, key=lambda c: (c.at is None and c.state == "running", c.at is not None, c.at or facts.now)):
        newest[(c.name, c.app)] = c.state
    if pr.base == pr.default_branch and facts.required:
        wanted = [(name, app) for name, app in facts.required if name not in NOT_CI]
        states = {}
        for name, app in wanted:
            of = {a: s for (n, a), s in newest.items() if n == name}
            found = list(of.values()) if app is None else [of[a] for a in (app, None) if a in of][:1]
            states.setdefault(name, []).extend(found or ["running"])
    else:
        states = {}
        for (n, _), s in newest.items():
            if n not in NOT_CI:
                states.setdefault(n, []).append(s)
    failed = sorted(n for n, s in states.items() if "failed" in s)
    running = sorted(n for n, s in states.items() if n not in failed and "running" in s)
    if failed:  # the end of the sentence must outlast a long name
        return f"Waits for CI: {plain(failed[0], 60)} did not pass" + (f", and {len(failed) - 1} more" if len(failed) > 1 else "")
    if running:
        return f"Waits for CI: {plain(running[0], 60)}" + (f" and {len(running) - 1} more" if len(running) > 1 else "") + " not finished"
    return ""


def size(pr: PullRequest, facts: Facts) -> int:
    """Changed lines without lock files and generated ones, which is what CodeRabbit's list
    of ignored files is (cubic's leaves tests out too). Everything, when the files are not
    known: rather too high than too low."""
    return sum(n for p, n in pr.files if not facts.coderabbit_ignores.skips(p)) if pr.files else pr.lines


def _cannot(bot: Bot, pr: PullRequest, facts: Facts) -> str:
    """Why this bot is never asked about this pull request as it is, or ""."""
    if bot.key == "coderabbit" and pr.files and all(facts.coderabbit_ignores.skips(p) for p, _ in pr.files):
        return "ignores every changed file"
    if bot.key == "cubic":
        lines = sum(n for p, n in pr.files if not facts.cubic_ignores.skips(p)) if pr.files else pr.lines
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
        return Decision("success", f"Override: {OVERRIDE} in a review by {who}", log=log)

    # Every bot, also one that is not in the order: a person may have asked it.
    for v in views.values():
        if v.busy_since:
            return Decision("pending", f"{v.bot.name} is reviewing (since {clock(v.busy_since, now)})", log=log, faults=faults)
        if v.waiting:
            return Decision("pending", f"Asked {v.bot.name} at {clock(v.asked[-1].created, now)}", log=log, faults=faults)
    if pr.in_queue:
        return Decision("pending", "In the merge queue without a bot review of its latest commit", log=log, faults=faults)
    if why := ci(pr, facts):
        return Decision("pending", why, log=log, faults=faults, said="Waits for the CI checks")
    settled = max(pr.pushed, pr.ready) + facts.quiet
    if now < settled:
        return Decision("pending", f"Waits until {clock(settled, now)} for more pushes", log=log, faults=faults)

    if not pr.all_comments:
        return Decision("pending", "Too many comments to read them all, so no request: an earlier one could be missing", faults=faults,
                        log=log + [f"only its newest {len(pr.comments):,} comments were read: ask a bot by hand, or use {OVERRIDE}"])

    order = [BOTS[k] for k in facts.order]
    known = [b for b in order if b.incremental and views[b.key].known]
    if known:  # the one that reviewed it last goes first, since it now reads the new commits only
        last = max(known, key=lambda b: _last_review(pr, views[b.key]))
        order = [last] + [b for b in order if b is not last]
    large = bool(facts.large) and size(pr, facts) > facts.large
    if not pr.trusted:  # also a large one: the paid allowance is for the organization's own
        order = [b for b in order if b.key == "coderabbit"]
        large = False
    elif large and "codex" not in facts.order:
        log.append(f"over {facts.large:,} changed lines, which is Codex's, but Codex is not in use: the usual order")
        large = False
    elif large:
        order = [BOTS["codex"]]
        log.append(f"over {facts.large:,} changed lines: Codex only")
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
            if at - now <= facts.patience:
                return Decision("pending", f"Waits for {bot.name}, free again after {_soon(at, now)}", log=log + no, faults=faults)
            no.append(f"{bot.name} {why}")
            later.append((at, bot))
        elif bot.key == "coderabbit" and facts.coderabbit_busy_with:
            return Decision("pending", f"Next in line for CodeRabbit, after {facts.coderabbit_busy_with}", log=log + no, faults=faults)
        else:
            # New commits only, if what it read is still here and that was not tried yet.
            body = bot.more if v.read and not v.tries else bot.full
            return Decision("pending", f"Asked {bot.name} at {clock(now, now)}", ask=Ask(bot, body), log=log + no, faults=faults)
    if large:  # pending also when its tries are used up: no other bot is coming
        when = f", next try after {_soon(later[0][0], now)}" if later else ""
        return Decision("pending", f"Over {facts.large:,} lines, so Codex only (or an owner's {OVERRIDE}). {no[0]}{when}", log=log + no, faults=faults)
    if later:
        at, bot = min(later, key=lambda x: x[0])
        return Decision("pending", f"No review bot is free. {bot.name} is asked again after {_soon(at, now)}", log=log + no, faults=faults)
    return Decision("failure", "No review bot will read this commit. A code owner can review it with " + OVERRIDE, log=log + no, faults=faults)
