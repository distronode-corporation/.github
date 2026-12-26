# distronode-corporation/.github

This repository holds what the Distronode Corporation organization on GitHub shares across
its repositories: the organization profile, the default community health files, the
organization's governance, and a few workflows that other repositories call.

## The organization profile

[profile/README.md](profile/README.md) is the page shown at
[github.com/distronode-corporation](https://github.com/distronode-corporation): what we build,
the projects, where to get the apps and how to reach us. Its logos are in `profile/assets/`.

## Default community health files

GitHub uses the files below for every public repository in the organization that does not
have its own copy. A repository's own file always wins: if it has a SECURITY.md, that is the
one GitHub shows, and this one is ignored there.

| File | What it covers |
| --- | --- |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | The Contributor Covenant 2.1, and where to report a breach. |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to contribute to a repository here, when it has no CONTRIBUTING.md of its own. |
| [SECURITY.md](SECURITY.md) | How to report a vulnerability privately, and what happens next. |
| [SUPPORT.md](SUPPORT.md) | Where to ask a question, report a bug or suggest an idea. |
| [.github/ISSUE_TEMPLATE/](.github/ISSUE_TEMPLATE/) | The bug report and feature request forms, and the links shown beside them. |
| [.github/PULL_REQUEST_TEMPLATE.md](.github/PULL_REQUEST_TEMPLATE.md) | The outline a new pull request starts from. |

Issue templates are all or nothing: a repository with any valid template or `config.yml` in
its own `.github/ISSUE_TEMPLATE` folder uses only its own, and none of these.

GitHub does not offer a default licence, so [LICENSE](LICENSE) (Apache-2.0) covers this
repository alone. Every other repository carries its own LICENSE file.

## Governance

[GOVERNANCE.md](GOVERNANCE.md) says how the projects here are run: the roles, how a change is
accepted, how a vulnerability report is handled, how releases are made and credited, and what
happens if a maintainer is no longer available. It applies to every repository that has no
GOVERNANCE.md of its own.

## Workflows

Shared workflows, which other repositories call from a small workflow of their own pinned to
a commit of this repository:

- [public-hygiene.yml](.github/workflows/public-hygiene.yml): checks a public repository's
  issue, pull request, discussion and release text, and pull request commit messages, for
  things that must not be public. It fails on a finding and names only the rule, never the
  matched text. The rules are in `.github/public-hygiene/`.
- [review-threads.yml](.github/workflows/review-threads.yml): keeps a pull request red while
  any review thread on it is unresolved, through a `review-threads` commit status that a
  ruleset can require. The code is in `.github/review-threads/`.

This repository's own workflows:

- [public-text.yml](.github/workflows/public-text.yml): this repository's own caller of the
  public hygiene check, pinned like every other repository's.
- [review-threads-caller.yml](.github/workflows/review-threads-caller.yml): this
  repository's own caller of the review threads check.
- [check.yml](.github/workflows/check.yml): on every push to main and every pull request, no
  em or en dashes, workflow analysis with zizmor, a secret scan of the history with
  gitleaks, the unit tests of the shared checks, and the public hygiene caller's pin.
- [dco.yml](.github/workflows/dco.yml): on every pull request, checks that each commit it
  adds carries its author's Developer Certificate of Origin sign-off; Dependabot's commits in
  its own pull requests and GitHub's "Update branch" merges are exempt (see CONTRIBUTING.md).
- [scorecard.yml](.github/workflows/scorecard.yml): the OpenSSF Scorecard for this
  repository, weekly and on every push to main, published to code scanning and the public
  Scorecard API.
- [queue-watcher.yml](.github/workflows/queue-watcher.yml): every 5 minutes, puts a pull
  request back in its repository's merge queue after a removal that was not its own fault,
  and labels a real failure. Off until its GitHub App is set up; details in
  [.github/queue-watcher/README.md](.github/queue-watcher/README.md).
- [queue-watcher-selfcheck.yml](.github/workflows/queue-watcher-selfcheck.yml): weekly,
  checks that the queue watcher is still running and still covers the right repositories,
  and opens an issue here when it is not.
- [review-router.yml](.github/workflows/review-router.yml): every 5 minutes, gets one AI
  review bot to read the latest code of each open pull request, moves to the next bot when
  one is out of reviews, and reports it as the `bot-review` commit status. It only logs
  until the organization turns it on; details in
  [.github/review-router/README.md](.github/review-router/README.md).
- [public-hygiene-sweep.yml](.github/workflows/public-hygiene-sweep.yml): weekly, the same
  rules as the public hygiene check over the last eight days of text, and the earlier
  revisions of recent issues and pull requests, in every public repository that is not
  archived, reported privately. Off until the organization turns it on.

## This repository is public

Everything here, and everything in its issues, pull requests and discussions, is public.
Never put any of these in it:

- runbooks or operating procedures;
- hostnames, IP addresses, account or project ids, or other internal infrastructure detail;
- secret names, tokens, keys or credentials, even expired ones;
- IAM roles, policies or permissions;
- a list of weak spots, open security gaps or unfixed findings.

Report a security problem privately instead; see [SECURITY.md](SECURITY.md).

## Contributing

Changes to this repository follow [CONTRIBUTING.md](CONTRIBUTING.md) and
[GOVERNANCE.md](GOVERNANCE.md), like any other repository here. Questions go to
[Discussions](https://github.com/distronode-corporation/.github/discussions) or
opensource@distronode.com.
