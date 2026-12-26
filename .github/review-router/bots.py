"""The three review bots: how each is asked, and how each answers.

`read(bot, pr, now)` turns a bot's check runs and comments on one pull request into the
same few facts for all three: the commits it read, whether it is at work, and how it
answered the last request. Every pattern below was seen on real pull requests of this
organization, except Codex's refusals (marked), which are matched by a few plain words.

What counts as "the bot read this commit":

- CodeRabbit: its check run on the commit says `Result: Success - Review completed`, its
  feedback step ran, and it names this pull request. The green tick alone is not enough:
  CodeRabbit also reports success for a skipped review and for a review it carried forward.
- cubic: its check run on the commit is titled `AI review completed` and links to this
  pull request.
- Codex: its own summary comment holds a hidden state with this commit and `completed`.

Check runs carry the app that made them, and a comment carries its author and last editor,
which is how each is known to be the bot's own.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from snapshot import CODERABBIT, CODEX, CUBIC, Comment, PullRequest, Run

# No sign of the bot this long after a request: it is not coming. In 48 requests on real
# pull requests the first sign came within 26 seconds (CodeRabbit) and 13 seconds (cubic).
SILENT = timedelta(minutes=10)
# Requests to CodeRabbit are chat messages, and it takes 25 an hour from one account in the
# whole organization. The rest is left for people.
CODERABBIT_MESSAGES = 20
HOUR = timedelta(hours=1)
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def unfenced(text: str) -> str:
    """The lines outside fenced code blocks, by Markdown's rules: a request in one is a quotation."""
    out, fence = [], ""
    for line in text.splitlines():
        m = FENCE.fullmatch(line)
        if not fence and m and not (m[1][0] == "`" and "`" in m[2]):
            fence = m[1]
        elif not fence:
            out.append(line)
        elif m and m[1][0] == fence[0] and len(m[1]) >= len(fence) and not m[2].strip():
            fence = ""
    return "\n".join(out)


@dataclass(frozen=True)
class Bot:
    key: str
    name: str
    login: str
    full: str  # the request for a first review
    more: str  # the request for new commits only
    trigger: re.Pattern[str]  # a line of a comment that asks for a review
    slowest: timedelta  # a review still running after this long is given up
    tries: int  # requests per head commit
    incremental: bool = True  # after its first review it reads only the new commits

    def asked_in(self, body: str) -> bool:
        return self.trigger.search(unfenced(body)) is not None


BOTS = {b.key: b for b in (
    # Slowest finished review on 594 pull requests: 1,633 seconds. Its limit is hourly, so several tries.
    Bot("coderabbit", "CodeRabbit", CODERABBIT, "@coderabbitai review", "@coderabbitai review",
        # Alone on its line, or CodeRabbit does not take it as a command.
        re.compile(r"^\s*@coderabbitai\s+(?:full\s+)?review\s*(?:--[^\n]*)?$", re.I | re.M), timedelta(minutes=45), 8),
    # Slowest on the same: 2,162 seconds, and 6 took over 20 minutes. A bare mention is a full review too. Asked for new
    # commits only, it reviews nothing when the commit it read last is gone.
    Bot("cubic", "cubic", CUBIC, "@cubic-dev-ai review this PR", "@cubic-dev-ai incremental review",
        re.compile(r"^\s*@cubic(?:-dev-ai)?(?:\s*$|\b[^\n]*\b(?:review|rerun|ultrareview)\b)", re.I | re.M), timedelta(minutes=45), 3),
    # Slowest of 23: 146 seconds. It always reads the whole pull request.
    Bot("codex", "Codex", CODEX, "@codex review", "@codex review",
        re.compile(r"^\s*@codex\b(?!\s+security)[^\n]*\breview\b", re.I | re.M), timedelta(minutes=20), 3, incremental=False),
)}


@dataclass
class Answer:
    """How the bot answered: `refused` (with `until` when it said how long), `setup` (it is
    not set up for this account or repository: a fault to report), `stopped` (it began, and
    says it is no longer at it) or `silent`."""

    kind: str
    at: datetime
    why: str
    until: datetime | None = None
    commit: str = ""  # the commit its check run was on; "" for a comment
    if_asked: bool = False  # an automatic review it left out: no answer to a request


@dataclass
class View:
    bot: Bot
    read: dict[str, datetime] = field(default_factory=dict)  # commit: when its review finished
    known: bool = False  # it has reviewed this pull request before
    busy_since: datetime | None = None
    asked: list[Comment] = field(default_factory=list)  # requests by people who may ask
    waiting: bool = False  # the last request is neither answered nor given up
    tries: int = 0  # requests since the head was pushed
    answer: Answer | None = None  # how a review of this head came to nothing
    signs: list[datetime] = field(default_factory=list)  # each time the bot was seen


REVIEWED = "Result: Success - Review completed"  # how the summary of CodeRabbit's check run begins
MINUTES = re.compile(r"next included review (?:will be )?available in (?:(\d+) hours?(?: and |,? )?)?(?:(\d+) (minute|second)s?)?", re.I)
CHAT_LIMIT = re.compile(r"Rate Limit Exceeded.*?after \*\*(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC", re.S)
SOME_LEFT = re.compile(r"; [1-9]\d* remain after this review")
RESUMES = re.compile(r"resume on (\d{1,2}) ([A-Z][a-z]+) (\d{4})")
# `running` is the one seen; the rest are its usual names. Any other state is an end.
CODEX_RUNNING = ("running", "in_progress", "queued", "pending")
# Codex writes it before its first word: further down it could be a quotation.
STATE = re.compile(r"\s*(?:<!-- [\w-]+ -->\s*)*<!-- codex-review-state:v1 (\{[^\n]*?\}) -->")
# Codex's refusals have not been seen here. A comment that matches neither is no answer, so
# the request times out and the next bot is asked: the same result, some minutes later.
CODEX_LIMIT = re.compile(r"\b(?:usage|review|rate)[ -]limits?\b|\bquota\b|\bcredits\b", re.I)
CODEX_SETUP = re.compile(r"\b(?:create|connect|link|set ?up|sign ?in)\b[^.\n]{0,80}\b(?:account|environment)\b", re.I)


def may_ask(c: Comment, account: str) -> bool:
    """Whose request counts: the same people's as with the bots."""
    return not c.bot and (c.author == account or c.association in ("OWNER", "MEMBER", "COLLABORATOR"))


def signs(login: str, runs: list[Run], comments: list[Comment]) -> list[datetime]:
    """Each time a bot was seen: its check runs begin and end, and it writes and edits comments."""
    return [t for r in runs for t in (r.started, r.completed) if t] + [
        t for c in comments if c.bot and c.author == login for t in (c.created, c.changed)]


def run_ids(runs: list[Run], head: str) -> list[int]:
    """A bot's check runs on the head. One that waits names no time yet, so `signs` has none of it."""
    return sorted(r.id for r in runs if r.commit == head)


def wait_quoted(text: str) -> timedelta | None:
    m = MINUTES.search(text)
    if not m or not (m[1] or m[2]):
        return None
    small = int(m[2] or 0)
    return timedelta(hours=int(m[1] or 0), **({"seconds": small} if (m[3] or "").lower() == "second" else {"minutes": small}))


def resume_date(text: str) -> datetime | None:
    """`Reviews resume on 7 January 2027`: the start of that day, UTC."""
    m = RESUMES.search(text)
    try:
        return datetime.strptime(" ".join(m.groups()), "%d %B %Y").replace(tzinfo=timezone.utc) if m else None
    except ValueError:
        return None


def _own(pr: PullRequest, login: str) -> list[Comment]:
    """The bot's own comments, as it left them: one that somebody else edited is not its word."""
    return [c for c in pr.comments if c.bot and c.author == login and c.editor in ("", login)]


def _coderabbit(v: View, pr: PullRequest, answers: list[Answer], now: datetime) -> None:
    for r in pr.runs[CODERABBIT]:
        if r.status != "COMPLETED" or r.completed is None:
            continue
        done = (r.conclusion == "SUCCESS" and r.summary.startswith(REVIEWED)
                and re.search(r"Generate review feedback \| Completed\b", r.summary)
                and re.search(rf"/pull/{pr.number}\b", r.summary))
        if done:
            v.read[r.commit] = max(r.completed, v.read.get(r.commit, r.completed))
        elif r.title == "Review rate limited" or r.conclusion in ("FAILURE", "CANCELLED", "TIMED_OUT"):
            _refuse(answers, r, "is out of reviews" if r.title == "Review rate limited" else "stopped before the end")
        elif r.title != "Pull request review passed":  # a merge queue commit's
            _refuse(answers, r, "had nothing to read" if "No files" in r.title + r.summary else "skipped it", if_asked=True)
    for c in _own(pr, CODERABBIT):
        if "summarize by coderabbit.ai" in c.body:
            v.known = v.known or '"kind":"reviewed"' in c.body or "coveredCommitId" in c.body
            if "rate limited by coderabbit.ai" in c.body:
                wait = wait_quoted(c.body)
                answers.append(Answer("refused", c.changed, "is out of reviews", c.changed + wait if wait else None))
            elif "review in progress by coderabbit.ai" in c.body and now - c.changed < v.bot.slowest:
                v.busy_since = max(c.changed, v.busy_since or c.changed)
        elif m := CHAT_LIMIT.search(c.body):
            until = datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            answers.append(Answer("refused", c.created, "takes no more messages this hour", until))
        elif "review limit is currently reached" in c.body:
            wait = wait_quoted(c.body)
            # Also said of a review it then runs: the check run on the commit has the last word.
            if not any(r.started and r.started >= c.created for r in pr.runs[CODERABBIT]):
                answers.append(Answer("refused", c.created, "is out of reviews", c.created + wait if wait else None))


def _cubic(v: View, pr: PullRequest, answers: list[Answer], now: datetime) -> None:
    for r in pr.runs[CUBIC]:
        if r.status != "COMPLETED" or r.completed is None:
            continue
        if r.conclusion == "SUCCESS" and r.title == "AI review completed":
            if not re.search(rf"/pull/{pr.number}\b", r.url):
                continue  # the same commit, on another pull request
            v.read[r.commit] = max(r.completed, v.read.get(r.commit, r.completed))
        elif "limit" in r.title:
            _refuse(answers, r, "is out of lines this month", until=resume_date(r.summary))
        elif "not needed" in r.title:
            _refuse(answers, r, "does not read merge commits")
        else:
            _refuse(answers, r, "skipped it", if_asked="skipped by configuration" in r.title)
    for c in _own(pr, CUBIC):
        if "Couldn't start the review" in c.body:
            limit = "limit" in c.body
            answers.append(Answer("refused", c.created, "is out of lines this month" if limit else "would not start a review",
                                  resume_date(c.body)))


def _codex(v: View, pr: PullRequest, answers: list[Answer], now: datetime) -> None:
    for c in _own(pr, CODEX):
        m = STATE.match(c.body)
        if not m:
            if CODEX_SETUP.search(c.body):
                answers.append(Answer("setup", c.created, "is not set up for the account that asked"))
            elif CODEX_LIMIT.search(c.body):
                answers.append(Answer("refused", c.created, "is out of reviews"))
            continue
        try:
            state = json.loads(m[1])["code_review"]
            commit, status = state["commit_sha"], state["status"]
        except (ValueError, KeyError, TypeError):
            continue
        if status == "completed" and isinstance(commit, str):
            v.read[commit] = max(c.changed, v.read.get(commit, c.changed))
        elif status in CODEX_RUNNING:
            if now - c.changed < v.bot.slowest:
                v.busy_since = c.changed
        elif status:
            answers.append(Answer("stopped", c.changed, "stopped before the end", commit=str(commit or "")))


def _refuse(answers: list[Answer], r: Run, why: str, until: datetime | None = None, if_asked: bool = False) -> None:
    if r.completed:
        answers.append(Answer("refused", r.completed, why, until, r.commit, if_asked))


READERS = {"coderabbit": _coderabbit, "cubic": _cubic, "codex": _codex}


def read(bot: Bot, pr: PullRequest, account: str, now: datetime) -> View:
    v = View(bot)
    answers: list[Answer] = []
    v.asked = [c for c in pr.comments if may_ask(c, account) and bot.asked_in(c.body)]
    v.tries = sum(c.created >= pr.pushed for c in v.asked)
    runs = pr.runs.get(bot.login, [])
    for r in runs:
        # One that is queued names no time yet: it came with the last request, or with the push.
        since = r.started or max([pr.pushed, *(c.created for c in v.asked if r.commit == pr.head)])
        if r.status != "COMPLETED" and now - since < bot.slowest:
            v.busy_since = max(since, v.busy_since or since)
    READERS[bot.key](v, pr, answers, now)
    if pr.retargeted:
        v.read = {commit: at for commit, at in v.read.items() if at >= pr.retargeted}
    v.known = v.known or bool(v.read) or any(login == bot.login for login, _ in pr.reviewers)
    v.signs = signs(bot.login, runs, pr.comments)

    # What it said about this head: since the last request for it, or else since the push.
    last = v.asked[-1].created if v.asked else None
    since = last if last and last >= pr.pushed else pr.pushed
    said = [a for a in answers if a.at >= since and a.commit in ("", pr.head) and (v.tries or not a.if_asked)]
    if said:
        v.answer = max(said, key=lambda a: (a.at, a.until is not None))
    if last is None or v.busy_since or (v.tries and v.answer):
        return v
    if any(at >= last for at in v.read.values()):
        return v  # the request was for an earlier head, and that review is done
    seen = any(t >= last for t in v.signs)
    if now - last < (bot.slowest if seen else SILENT):
        v.waiting = True
    elif v.tries:
        v.answer = Answer("silent", last, "did not finish" if seen else "did not answer")
    return v


def coderabbit_free_at(prs: list[PullRequest], now: datetime) -> dict[tuple[str, str], datetime]:
    """When CodeRabbit can next review for an author in a repository: its limit is counted
    per author and repository. From the wait it quoted on any of their pull requests, and
    from the reviews it finished: here it has given one an hour, counted from the start of
    the last (139 of 140 pairs of reviews were an hour or more apart). Asking earlier is
    refused, which costs nothing but a comment and a few minutes."""
    free: dict[tuple[str, str], datetime] = {}
    for pr in prs:
        until, some_left = [], False
        for c in _own(pr, CODERABBIT):
            if "summarize by coderabbit.ai" not in c.body:
                continue
            some_left = some_left or SOME_LEFT.search(c.body) is not None
            if "rate limited by coderabbit.ai" in c.body and (wait := wait_quoted(c.body)):
                until.append(c.changed + wait)
        if not some_left:
            until += [r.started + HOUR for r in pr.runs[CODERABBIT] if r.started and r.summary.startswith(REVIEWED)]
        key = (pr.repo, pr.author)
        for t in until:
            if t > now and t > free.get(key, now):
                free[key] = t
    return free


def coderabbit_messages(prs: list[PullRequest], account: str, now: datetime) -> list[datetime]:
    """When the account sent CodeRabbit each message of the last hour, anywhere."""
    return sorted(c.created for pr in prs for c in pr.comments
                  if c.author == account and "@coderabbitai" in c.body and now - c.created < HOUR)


def messages_full_until(sent: list[datetime]) -> datetime | None:
    """When there is room for one more, if the router's part of the hour is used up."""
    return sent[-CODERABBIT_MESSAGES] + HOUR if len(sent) >= CODERABBIT_MESSAGES else None


def coderabbit_messages_free_at(prs: list[PullRequest], account: str, now: datetime) -> datetime | None:
    """When the account may send CodeRabbit another message, anywhere: None for now."""
    until = [datetime.strptime(m[1], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
             for pr in prs for c in _own(pr, CODERABBIT) if (m := CHAT_LIMIT.search(c.body))]
    if full := messages_full_until(coderabbit_messages(prs, account, now)):
        until.append(full)
    later = [t for t in until if t > now]
    return max(later) if later else None


def cubic_free_at(prs: list[PullRequest], old_runs: list[Run], now: datetime) -> datetime | None:
    """The day cubic reviews again: its monthly limit is one for the whole organization.
    A review it finished after saying so (the plan changed) overrules it."""
    refused: tuple[datetime, datetime] | None = None
    finished: datetime | None = None
    for r in [r for pr in prs for r in pr.runs[CUBIC]] + old_runs:
        if r.status != "COMPLETED" or r.completed is None:
            continue
        if r.title == "AI review completed":
            finished = max(r.completed, finished or r.completed)
        elif "limit" in r.title and (until := resume_date(r.summary)) and (refused is None or r.completed > refused[0]):
            refused = (r.completed, until)
    for pr in prs:
        for c in _own(pr, CUBIC):
            if "Couldn't start the review" in c.body and (until := resume_date(c.body)) and (refused is None or c.created > refused[0]):
                refused = (c.created, until)
    if refused is None or refused[1] <= now or (finished and finished > refused[0]):
        return None
    return refused[1]


def codex_free_at(prs: list[PullRequest], now: datetime) -> tuple[datetime, Answer] | None:
    """When to ask Codex again after it refused, on any pull request: its allowance and its
    set-up are the account's, not a repository's. It does not say how long, so the wait is
    a fixed one, unless it finished a review since."""
    v, answers = View(BOTS["codex"]), []  # type: tuple[View, list[Answer]]
    for pr in prs:
        _codex(v, pr, answers, now)
    answers = [a for a in answers if a.kind != "stopped"]  # one review's end, not the account's
    if not answers:
        return None
    last = max(answers, key=lambda a: a.at)
    until = last.at + (6 * HOUR if last.kind == "setup" else 3 * HOUR)
    return None if until <= now or any(at > last.at for at in v.read.values()) else (until, last)


def down_until(views: list[View], now: datetime) -> datetime | None:
    """A bot that gave no sign of life after a request, and none anywhere since, is left
    alone for two hours, so every other pull request does not wait for it in turn."""
    missed = [v.answer.at for v in views if v.answer and v.answer.kind == "silent" and v.answer.why == "did not answer"]
    if not missed:
        return None
    last = max(missed)
    if last + 2 * HOUR <= now or any(t > last for v in views for t in v.signs):
        return None
    return last + 2 * HOUR
