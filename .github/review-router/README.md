# Review router

A scheduled job (`.github/workflows/review-router.yml`, every 5 minutes) that gets exactly
one AI review bot to read the latest code of each open pull request, and reports the result
as the commit status `bot-review`, which a ruleset can require. It runs here for the
repositories in `repos.txt`; none of them needs a workflow of its own.

The bots are asked one at a time, in this order: CodeRabbit, cubic, Codex. When one is out
of reviews, is not set up or does not answer, the next one is asked.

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

What the bots find does not change the status: the open threads are `review-threads`' job.

- **Never two bots.** Any unanswered request holds the router back, whoever posted it: the
  router, a person with a role in the organization, or another tool. So does a bot's own
  running check. Just before a request it reads the pull request again.
- **New commits.** The bot that reviewed the pull request last is asked first. A push while
  a bot is reviewing waits for that review, then the new head gets its own request. The
  request is for the new commits only, unless what the bot read is gone (a force-push).
- **Merges from the base branch** need no new review only if each merged parent is in the
  base branch and the pull request's own change holds no line it did not hold before. A
  conflict resolved by hand with new code gets a review.
- **Release branches** require no CI checks, so there every check on the head must be green.
- **A merge group** is a new commit that no bot reads. It gets `success` when its pull
  request and all ahead of it had `success` on the very commits that were queued.

### Exempt

- Dependabot's pull requests, while every commit that is not a merge is Dependabot's.
- A `release/*` branch into the default branch.
- Pull requests that change only files both CodeRabbit and cubic are set to ignore. The
  lists are read from the bots' own configuration on every run, never copied here. The two
  lists differ, so a file that only one of them ignores is not exempt: the other bot is
  asked. If a list cannot be read, nothing is ignored.

Special cases: cubic is not asked over 3,000 changed lines (counting only files it reads),
for a bot's pull request, or when the head is a merge commit, since it refuses those. A
pull request from outside the organization gets CodeRabbit only, and waits for it.

### Override

A code owner can add the label `bot-review-override`. It counts only if the account that
last added it is a user named in the repository's CODEOWNERS (or, where that names only
teams, in this repository's), and only until the next push. Anyone else's is ignored and
logged.

## How it knows

Nothing is stored between runs. Everything is read again from GitHub each time.

| Bot | What counts as "read this commit" | What does not |
| --- | --- | --- |
| CodeRabbit | Its check run on the commit says `Review completed`, the feedback step completed, and it names this pull request | A green check alone: it is also green for a skipped review and for one carried forward from an earlier commit |
| cubic | Its check run on the commit is titled `AI review completed` and links to this pull request | "Not needed for merge commit", "line limit reached" |
| Codex | Its own comment, last edited by itself, holds this commit with status `completed` | Any other comment |

A check run carries the app that made it and a comment carries its author and last editor,
so nobody else can write these.

**The router's own comment is not evidence.** It holds a hidden marker
(`<!-- review-router:v1 ... -->`) with the requests it made. People and tools post from the
same account, so neither the author nor the marker proves that the router wrote it. The
marker is therefore only a record: a request it lists is believed only if that request is
itself on the pull request, from that account and to that bot, and no verdict is ever taken
from it. A forged, copied or stale marker changes nothing.

### Limits and waiting

| | CodeRabbit | cubic | Codex |
| --- | --- | --- | --- |
| Its limit | One review an hour per author and repository, as measured; the wait it quotes is used when it gives one | Monthly, for the whole organization; it names the day it is back | Not quoted: asked again after 3 hours |
| Slowest review seen | 14.4 minutes of 155 | 9 minutes of 184 | 2.4 minutes of 23 |
| Given up after | 30 minutes | 20 minutes | 20 minutes |
| Requests per commit | 8 | 3 | 3 |

- No sign of a bot within 10 minutes of a request counts as no answer (the slowest first
  sign was 26 seconds). It is then left alone for 2 hours everywhere, unless it is seen.
- A limit one pull request ran into holds for all that share it, merged ones included.
- CodeRabbit takes 25 messages an hour from one account; the router stops at 20.
- At most 6 requests per run.

Codex's words for a refusal have not been seen here. They are matched by a few plain words,
and one that is not recognised times out: the same result, 10 to 20 minutes later. If it is
not set up for the account that asks, the run logs an error.

## Switches

| Name (repository variable unless noted) | Effect |
| --- | --- |
| `REVIEW_ROUTER_LIVE` | `all`, or a comma-separated list of repositories to write in. Unset: log only. A name that is not in `repos.txt` fails the run |
| `REVIEW_ROUTER_BOTS` | The bots and their order; default `coderabbit,cubic,codex` |
| `REVIEW_ROUTER_QUIET_MINUTES` | Minutes without a push before a request; default 5 |
| `REVIEW_ROUTER_ACCOUNT` | The account the write token belongs to; default `distronode-com` |
| `REVIEW_ROUTER_TOKEN` (Actions secret) | The write token. Without it a run only logs; it does not fail |
| `dry_run` (workflow_dispatch input, on by default) | The whole run only logs |

## Tokens

Reading uses the job's own `GITHUB_TOKEN`: all of it is public data, and a fine-grained
token cannot read check runs. Writing uses `REVIEW_ROUTER_TOKEN`, a fine-grained personal
access token, because the bots take requests from a person's account and not from an app. Only
the last step gets it (a test pins that). It needs exactly this, on the repositories in
`repos.txt`:

| Permission | Why |
| --- | --- |
| Pull requests: write | The two kinds of comment |
| Commit statuses: write | `bot-review` |
| Metadata: read | Always included |

With 22 open pull requests a run cost 26 GraphQL points in 11 requests, about 312 points an
hour, where the job's token has at least 1,000. It makes no REST calls, except about three
for a pull request whose reviewed commit was followed by a merge. The log's last line says
what a run cost.

## Files

`snapshot.py` reads GitHub, `bots.py` knows how each bot asks and answers, `ignored.py` the
files they ignore, `decide.py` is the decision, without network or clock, and `router.py`
makes the plan and carries it out.

## Tests

```sh
python3 -I -B -m unittest discover -v -s .github/review-router -t .github/review-router
```

`fixtures/pulls.json` holds real pull requests of this organization as GitHub returned
them, trimmed, without the names of outside contributors.
