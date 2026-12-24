# Queue watcher

A scheduled job (`.github/workflows/queue-watcher.yml`, every 5 minutes) that looks after
pull requests the merge queue removed for reasons that were not their own fault. It runs
here, in the organization's `.github` repository, for the repositories listed in
`repos.txt`, each of which has an active `merge_queue` rule on its default branch. No
repository needs a caller workflow.

The App token is scoped to exactly the repositories in `repos.txt` (and the App must be
installed on each of them, or the token cannot be minted). To cover a new repository, add
its name there in the same pull request that turns its merge queue on. The weekly
self-check compares the list with the organization's public repositories that have a
merge queue rule and reports any difference.

## Hard limits

The watcher, in this version and every later one:

- never approves a pull request;
- never merges one (it only puts an already approved pull request back in the queue, and
  the queue merges it under the repository's own rules);
- never pushes, and never creates a ref, a tag or a release;
- never edits code, files or branches;
- never reads, writes or prints a secret other than using its own App key to get a token;
- uses Contents: write for the merge queue mutation alone, through a token scoped to the
  one repository of the pull request and minted just before that mutation.

Its only writes are: a comment, creating one of its own labels in a repository and adding
it to or removing it from a pull request, and putting a pull request in the merge queue (`Actions` in `queue_watcher.py` is the complete list;
`enqueue.py` sends the one mutation).

## App permissions

The App holds Contents: write because GitHub refuses `enqueuePullRequest` (and
`enablePullRequestAutoMerge`) to an installation token without it, even with Merge queues:
write. The workflow keeps that permission out of everything else with two tokens; a test
pins both lists and the step that uses the second.

The `watch` job's token, scoped to `repos.txt`, reads, comments and labels. It cannot put
a pull request in a queue:

| Permission | Why |
| --- | --- |
| Pull requests: write | Comments and labels |
| Contents: read | CODEOWNERS |
| Checks: read | Check runs and check suites of a commit |
| Actions: read | Merge-group workflow runs and their jobs |
| Metadata: read | Branch rules, collaborator permission |

The `requeue` job's token, minted once per planned re-queue, scoped to that pull
request's one repository, used by one step that runs `enqueue.py` (one mutation, no other
call), and revoked when that leg ends:

| Permission | Why |
| --- | --- |
| Contents: write | Required by GitHub for `enqueuePullRequest`; never used to push |
| Merge queues: write | `enqueuePullRequest` |
| Pull requests: write | `enqueuePullRequest` |

## What it does (module `requeue`)

For each open pull request whose latest removal from the queue is newer than its latest
add:

| Removal | What the watcher does |
| --- | --- |
| `checks_timed_out` | Re-queue once per head commit, if approved after the last push |
| `failed_checks`, and every check that had failed by the removal was a GitHub Actions job cancelled before any runner ran a step of it (capacity) | Same as a timeout |
| `failed_checks`, anything else | Label `queue-failed`, and one comment listing the failed checks with links to their logs |
| A second timeout or capacity removal at a commit it already re-queued | No re-queue; the same one-time notice as a real failure |
| A re-queue that is still not in the queue 30 minutes after it was planned | No more tries at that commit; label `queue-failed` and one comment saying so; the label `needs-reapproval` is removed |
| Approval missing or older than the last push | Label `needs-reapproval` and one comment; the next run re-queues once a code owner approves |
| `manual`, `merged`, a merge conflict, anything else | Nothing |
| Already back in the queue, or a draft | Nothing |

Details, all in `requeue.py`:

- **One action per head commit.** The watcher records each action in a hidden marker in
  its own comment, `<!-- queue-watcher:requeued sha=... -->` (also `failed`,
  `reapproval`). Only the App's own comments count. A new push starts over.
- **When the head was pushed.** Not from the review's `commit` field: after a force-push
  the API can report an older approval against the new head. The push time is the latest
  of the head commit's committer date, any force-push event that produced this head, and
  the earliest check suite on the commit. With neither of the last two the push time is
  unknown and no approval counts.
- **Who can approve.** Users named in the base branch's CODEOWNERS. A team entry cannot be
  expanded with the App's permissions, so a team member's approval does not count. With
  no CODEOWNERS user entry, anyone with write access counts. Never the author, and
  only an account GitHub gives the type `User`: never a bot, a deleted account or any
  other type.
- **What failed.** The entry's last merge group: its GitHub Actions jobs (with their
  steps) and any other app's check runs, counting only what completed by the time of the
  removal. Jobs still running then were cancelled by the removal and do not count. A
  required commit status is not visible with the App's permissions, so a removal with no
  failed check run gets the real-failure notice, never a re-queue.
- **Re-queue safety.** The `watch` job decides and writes the `requeued` marker, then
  plans the re-queue in its output; the `requeue` job sends it. The mutation carries the
  head commit the watcher checked (`expectedHeadOid`), so GitHub refuses it if a push
  landed in between. A re-queue counts as done once the pull request was added to the
  queue after its marker. If the `requeue` leg failed or GitHub refused, the next run sees
  a marker with no add after it and plans the re-queue again (same checks, no new
  comment) until the marker is `RETRY_MINUTES` (30) old, about six tries. Then it posts
  the one-time notice, with or without an approval, and does nothing more at that commit:
  a new approval does not start the tries again, a new push starts over, and anyone who
  may can still add it to the queue by hand. At most `MAX_REQUEUES` (20) re-queues are
  planned per run, and each run starts
  its pass at a different repository (by run number), so one repository's retries cannot
  take every slot run after run. A dry run sends none to the `requeue` job, so it does
  not run and no write token is minted; the log and the step summary instead count and
  list the re-queues a live run would plan (same cap, same one per head commit).
- **Never the same comment twice.** GitHub has no "comment once", so runs must not
  overlap: the workflow's `concurrency` group allows one at a time (a test pins it). The
  notice that ends the retries also reads the App's comments again just before it.
- **Reading everything.** Every review page (review bots write many), up to
  `MAX_PAGES` (20) pages of 100, and every attempt of each job and check run, so a re-run
  after the removal cannot hide a failure. A pull request past that cap is not acted on:
  its repository's step logs an error and the run fails.

## Switches

| Name (repository variable or input) | Effect |
| --- | --- |
| `QUEUE_WATCHER_CLIENT_ID` (variable) | The App's client ID. The job does not run until it is set. |
| `QUEUE_WATCHER_PRIVATE_KEY` (Actions secret) | The App's private key. |
| `QUEUE_WATCHER_DRY_RUN` (variable) | `all`, or comma-separated modules, that only log what they would do. No dry run: unset, `false`, `0`, `no` or `none`, in any letter case. With a space or anything else around it, such a value is a dry run of every module |
| `dry_run` (workflow_dispatch input, on by default) | The whole run only logs |
| `QUEUE_WATCHER_MODULES` (variable) | Comma-separated modules to run; default `requeue`. A list that names none fails the run |

## Adding a module

A module is a class with a `name` and a `run(api, repo, act, bot, out)` method, added to
`_registry()` in `queue_watcher.py`. The runner reads each repository's open pull requests
once and hands them to every enabled module, each with its own `Actions` object and its
own dry-run switch. The run name says `live` only when no module is in dry run. A module that needs a new kind of write adds it to `Actions` (so the
dry-run log covers it) and lists the App permission it needs here.

## Is it still running?

`.github/workflows/queue-watcher-selfcheck.yml` runs weekly. It opens an issue (or
comments on the open one) and fails when the watcher workflow is not active, has no
successful live run started in the last hour, or `repos.txt` has drifted from the
organization's merge-queue repositories; it closes the issue when all is well again. It
runs even while the watcher is switched off: before the watcher has ever run it passes
quietly, and after that a missing `QUEUE_WATCHER_CLIENT_ID` is reported like any other
stop. Only an open issue opened by `github-actions[bot]` (type Bot, the job's own token)
with the self-check marker counts as its issue.

A live run is one of `main` that acted on the queues, scheduled or dispatched. GitHub
starts the scheduled runs hours apart at times, so the check does not look for them
alone. The workflow's `run-name` says the mode, since the list of runs shows it nowhere else:

| Run name | When | Counts |
| --- | --- | --- |
| `Queue watcher: live` | A schedule, or a dispatch with `dry_run` off, while `QUEUE_WATCHER_DRY_RUN` is unset or exactly `false`, `0`, `no` or `none` (any letter case) | Yes |
| `Queue watcher: dry run` | Everything else | No |
| Any other name | A run from before the run name existed, or one that cannot be read | No |

GitHub makes the name before the run reads its mode. So a run named live can still be a dry
run if `QUEUE_WATCHER_DRY_RUN` was set while it waited, or, since GitHub does not say
whether a re-run gets a new name, if it was re-run after that. The age is counted from
when the run was created, which a re-run does not change.

The check reads back past runs that do not count, up to the 1,000 runs GitHub returns.
Just after the run name is added, no run has it yet: until the first live run has finished
(minutes, if runs are dispatched every 5 minutes), the check reports the watcher and says
that the older runs do not state their mode. Start it by hand after that run; it then
passes and closes its issue.

A re-queue GitHub refuses fails its run on purpose. The retries for one pull request end
after 30 minutes, inside the self-check's hour, and the run that stops them succeeds: so
one stuck pull request is reported on that pull request, not as a stopped watcher.

Its blind spot: GitHub disables every schedule of a public repository after 60 days
without activity, the self-check's own schedule included, and a disabled workflow cannot
report itself. To cover that, a scheduled workflow in another, busier repository can run
the same age check against this repository's watcher. This repository is public, so the
read needs only that workflow's own `GITHUB_TOKEN` (no extra permission):

```yaml
      - name: The organization's queue watcher ran live in the last hour
        env:
          GH_TOKEN: ${{ github.token }}
          OWNER: ${{ github.repository_owner }}
        run: |
          set -euo pipefail
          wf="repos/$OWNER/.github/actions/workflows/queue-watcher.yml"
          state=$(gh api "$wf" --jq .state)
          if [ "$state" != active ]; then
            echo "::error::The queue watcher's workflow is $state, not active."
            exit 1
          fi
          # Only a run that says it was live: not a dry run, nor one that says neither.
          # GitHub returns at most 1,000 runs for this search: 10 pages of 100.
          last=""
          for page in {1..10}; do
            runs=$(gh api "$wf/runs?branch=main&status=success&per_page=100&page=$page")
            last=$(jq -r '[.workflow_runs[] | select(.display_title == "Queue watcher: live")][0].created_at // ""' <<< "$runs")
            count=$(jq '.workflow_runs | length' <<< "$runs")
            if [ -n "$last" ] || [ "$count" -lt 100 ]; then break; fi
          done
          if [ -z "$last" ]; then
            echo "::error::The queue watcher has no successful live run among its newest successful runs (up to 1,000)."
            exit 1
          fi
          age=$(( ($(date +%s) - $(date -d "$last" +%s)) / 60 ))
          echo "The queue watcher's last successful live run started $age minutes ago."
          if [ "$age" -gt 60 ]; then
            echo "::error::The queue watcher's last successful live run started $age minutes ago (limit 60)."
            exit 1
          fi
```

Re-enabling a disabled workflow through the API needs `Actions: write`, which this App
does not have. Until it does, a disabled watcher is re-enabled from the Actions tab.

## Tests

```sh
python3 -I -B -m unittest discover -v -s .github/queue-watcher -t .github/queue-watcher
```

The fixtures in `fixtures/` follow the shapes of real API responses (merge-group runs,
their jobs with and without a runner, check runs, the pull request and its timeline).
