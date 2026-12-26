# Review router

A scheduled job (`.github/workflows/review-router.yml`, every 5 minutes) that gets exactly
one AI review bot to read the latest code of each open pull request, and reports the result
as the commit status `bot-review`, which a ruleset can require. It runs here for the
repositories in `repos.txt`; none of them needs a workflow of its own.

The bots are asked one at a time, in this order: CodeRabbit, cubic, Codex. When one is out
of reviews, is not set up or does not answer, the next one is asked. A large pull request
goes straight to Codex.

**Off by default.** Without `REVIEW_ROUTER_LIVE` and the write token, a run logs what it
would do and changes nothing.

## Hard limits

The router never approves, merges, pushes, labels, or edits a pull request, and never runs
anything from one. Its only writes are a comment that asks a bot for a review, one comment
of its own per pull request, and the `bot-review` status.

## What it does

It looks at every open pull request that is not a draft and goes into the default branch or
a `release/*` branch. The first line that applies is the verdict (`decide.py`):

| Situation | `bot-review` |
| --- | --- |
| A bot read the head commit, or an earlier one with only merges from the base branch since | success |
| Exempt (below), or a code owner's override | success |
| A bot is reviewing, or was asked and may still answer | pending |
| In the merge queue, a required CI check is not green, or the last push is under 5 minutes old | pending |
| A bot is free | asked; pending |
| Every bot is out for now | pending, with the time of the next try |
| Every bot was asked as often as it may be at this commit | failure |
| A large pull request, and Codex is out | pending, with the time of the next try |
| More comments than can be read (1,100) | no request; pending |

What the bots find does not change the status: the open threads are `review-threads`' job.

- **Never two bots.** Any unanswered request holds the router back, whoever posted it: the
  router, a person with a role in the organization, or another tool. So does a bot's own
  running check. A request in a fenced code block is a quotation and does not count. Just
  before a request it looks at the pull request again: after a push, a new base branch,
  somebody's request, or a bot that queued a check, began, answered or wrote since, it posts
  no request, and the status says why. GitHub has no lock for this, so a request that somebody else posts in the
  very same second can still bring a second bot.
- **A success is decided twice.** The successes are written last, one at a time. Right
  before each, its pull request, or for a merge group the queue up to it, is read again and
  decided again by the same code. A success is written only when this second look gives it
  for the same commit. If not, the commit gets what the second look says, and `pending` when
  it cannot be read again. It asks no bot, and uses what git said about merges in the first
  look. Reading and writing are separate calls: seconds apart as a rule, and more for a pull
  request with many pages to read. After 2 minutes no further second look starts, and the
  rest waits for the next run.
- **Large pull requests** are Codex's alone: more than 1,000 changed lines (added and
  removed), without lock files and generated files, which is what CodeRabbit's list of
  ignored files is. If the files are too many to read, every line counts. CodeRabbit and
  cubic are not asked, also not when Codex is out. A review one of them did finish on the
  head still counts. The size is read again for each push. Where Codex is not among the
  bots in use, the usual order holds, and the log says so.
- **New commits.** CodeRabbit and cubic read only what is new after their first review, so
  the one of them that reviewed the pull request last is asked first. Codex reads all of it
  every time, so having asked it once is no reason to ask it again. A push while
  a bot is reviewing waits for that review, then the new head gets its own request. The
  request is for the new commits only, unless what the bot read is gone (a force-push).
- **Merges from the base branch** need no new review when they add nothing: the merged
  parent is in the base branch, and the merge is the one git makes by itself from the two
  parents, without a conflict (`merges.py`). Files both CodeRabbit and cubic are set to
  ignore and the root `CHANGELOG.md` may differ or have had a conflict. Any other
  difference or conflict, a merge of more than two parents, and one that git gives no
  clear answer about get a review. cubic does not read a merge commit, so that review is
  another bot's.
- **A pull request that cannot be read** in its turn gets `pending`, whatever it had. While
  the fault lasts, those words are written once and not in every run, and so is the reason
  for a request that failed: GitHub takes 1,000 statuses per commit and context, and a
  success still has to fit in afterwards. They are written again only when the status that
  is there cannot be read either, so that an earlier success never stays.
- **Two pull requests with the same head** share one status, since a status belongs to a
  commit: `success` when both pass, or else what the other one waits for. A success names
  the pull requests and base branches it is for, at the end of its link.
- **CI checks** are the ones the default branch requires. A check that belongs to an app is
  that app's check run; a commit status of the same name counts when the app has none.
  Release branches require no CI checks, so there every check on the head must be green.
- **A merge group** is a new commit that no bot reads. It gets `success` when its pull
  request and all ahead of it pass in the same run, on the very commits that were queued.

### Exempt

- Dependabot's pull requests, while every commit is Dependabot's own, signed by GitHub, or
  a merge that adds nothing (the rule for merges above).
- A `release/*` branch into the default branch, if every commit in it is the merge of
  another pull request that had a `bot-review` success when it was merged, or a merge that
  adds nothing. The success has to be from the router's account and to name that pull
  request and its base branch. When the status changed after the merge, the commit's
  history says what it was, as far as its latest 1,000 statuses go back. Any other commit,
  or one without that proof, gets the whole release a normal review.
- A new version of the organization's own text check: one line in one file, the same `uses:`
  line with another full commit id, which is on this repository's default branch and ahead
  of the old one. If that cannot be checked, the pull request is reviewed.
- Pull requests that change only files both CodeRabbit and cubic are set to ignore, and
  rename none, since GitHub names a renamed file by its new name alone. The
  lists are read from the bots' own configuration on every run, never copied here. The two
  lists differ, so a file that only one of them ignores is not exempt: the other bot is
  asked. If a list cannot be read, nothing is ignored.

Special cases: cubic is not asked over 3,000 changed lines (counting only files it reads),
for a bot's pull request, or when the head is a merge commit, since it refuses those. A
pull request from outside the organization gets CodeRabbit only, however large, and waits
for it.

### Override

A code owner submits a review of the pull request, as a comment or an approval, whose first
line is `bot-review-override`: from the first column, with nothing else on it. Only empty
lines may come before it, and anything may follow below. Anywhere else in a review it does
not count. It holds for exactly the commit that GitHub
records for that review, so a push ends it, and so does another base branch. A code owner is
a user named in the repository's CODEOWNERS (or, where that names only teams, in this
repository's). The review counts while it is not dismissed and only its author has edited
it. To take it back, edit the line out or dismiss the review. One that does not count is logged with the reason.

### What it repeats

All of the router's words go through one function (`plain`), which keeps letters, digits
and common punctuation of the names it repeats (checks, branches, logins). Its comment names
no checks.

## How it knows

Nothing is stored between runs. Everything is read again from GitHub each time.

| Bot | What counts as "read this commit" | What does not |
| --- | --- | --- |
| CodeRabbit | Its check run on the commit says `Review completed`, the feedback step completed, and it names this pull request | A green check alone: it is also green for a skipped review and for one carried forward from an earlier commit |
| cubic | Its check run on the commit is titled `AI review completed` and links to this pull request | "Not needed for merge commit", "line limit reached" |
| Codex | Its own comment, last edited by itself, holds this commit with status `completed` | Any other comment |

A check run carries the app that made it, and a comment its author and last editor.

**The router's own comment is a record, not evidence.** It holds a hidden marker
(`<!-- review-router:v1 ... -->`) with the requests it made. A request listed there counts
when that request is itself on the pull request, from the router's account and to that bot.
No verdict is ever taken from the marker.

### Limits and waiting

| | CodeRabbit | cubic | Codex |
| --- | --- | --- | --- |
| Its limit | One review an hour per author and repository, as measured; the wait it quotes is used when it gives one | Monthly, for the whole organization; it names the day it is back | Not quoted: asked again after 3 hours |
| Slowest review seen | 27 minutes | 36 minutes | 3.2 minutes, of 25 |
| Given up after | 45 minutes | 45 minutes | 20 minutes |
| Requests per commit | 8 | 3 | 3 |

- No sign of a bot within 10 minutes of a request counts as no answer (the slowest first
  sign was 26 seconds). It is then left alone for 2 hours everywhere, unless it is seen.
- A limit one pull request ran into holds for all that share it, merged ones included.
- CodeRabbit takes 25 messages an hour from one account; the router stops at 20. It
  counts those on the pull requests it reads, and those of the same run.
- At most 6 requests per run, in the live repositories.
- Up to 60 pull requests over all repositories, every one is read in every run. When there
  are more, a run reads those in a merge queue, up to 20 in turn, and then the ones that
  changed last; with each, all that share its head. The turn goes by the run's number, so
  every one is read within a number of runs that the log names. One that is not read keeps
  its status and gets no request. Closed ones that changed in the last 2 hours are read
  too, for what the bots said there: at most 10 when there are more than 60 in all.
- 1,000 open pull requests of a repository are listed, the last changed first. More than
  that fails the run, after its writes. The ones left out are not looked at: they keep the
  status they have, or get the one of a listed pull request with the same head.

A replay of the real pull requests since 7 December 2026 gives about 9 Codex reviews a day
with all three bots in use, and about 22 (52 on the worst day) while cubic is out of lines
for the month.

Codex's words for a refusal have not been seen here. They are matched by a few plain words,
and one that is not recognised times out: the same result, 10 to 20 minutes later. If it is
not set up for the account that asks, the run logs an error.

## Switches

| Name (repository variable unless noted) | Effect |
| --- | --- |
| `REVIEW_ROUTER_LIVE` | `all`, or a comma-separated list of repositories to write in. Unset or empty: log only. A name that is not in `repos.txt` fails the run, and so does a value of only spaces or commas |
| `REVIEW_ROUTER_BOTS` | The bots and their order; default `coderabbit,cubic,codex` |
| `REVIEW_ROUTER_QUIET_MINUTES` | Minutes without a push before a request; default 5 |
| `REVIEW_ROUTER_LARGE_LINES` | Above this many changed lines a pull request is Codex's alone; default 1000, `0` for no such rule |
| `REVIEW_ROUTER_PATIENCE_MINUTES` | A bot that is free again within this many minutes is waited for, instead of asking a later one; default 0 |
| `REVIEW_ROUTER_ACCOUNT` | The account the write token belongs to; default `distronode-com` |
| `dry_run` (workflow_dispatch input, on by default) | The whole run only logs |

## Reading and writing

Reading uses the job's own `GITHUB_TOKEN`: all of it is public data. Writing uses a separate
token of a person's account, because the bots take requests from a person and not from an
app. Only the last step gets it (a test pins that). Without it a run only logs; it does not
fail.

The token has an end date. Each live run reads it: a warning from 14 days before, and a
failed run from 7 days before, after its writes. Without a token that step is skipped.

With 27 open pull requests a run cost 26 GraphQL points in 12 requests, about 300 points an
hour, where the job's token has at least 1,000. With 73 pull requests read in full it was
60 points in 12 seconds, so a full run fits too. The second look costs about 3 points for
each success to write. An open release pull request adds 7. A merge that is looked at costs
one REST call and about a second of git, and a new version of the text check up to three
REST calls. The log's last line says what the plan cost.

## Files

`snapshot.py` reads GitHub, `bots.py` knows how each bot asks and answers, `ignored.py` the
files they ignore, `merges.py` compares a merge with git's own (git 2.41 or newer),
`decide.py` is the decision, without network or clock, and `router.py` makes the plan and
carries it out.

## Tests

```sh
python3 -I -B -m unittest discover -v -s .github/review-router -t .github/review-router
```

`fixtures/` holds real pull requests of this organization as GitHub returned them,
trimmed, without the names of outside contributors.
