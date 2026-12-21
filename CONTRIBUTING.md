# Contributing

Thank you for helping. This is the organization's default guide, used by every repository
here that has no CONTRIBUTING.md of its own. Where a repository has one, that file is the
authority for it: its setup, its tests and the checks its CI runs.

How a change is reviewed and accepted, who holds which role and how a release is made is in
[GOVERNANCE.md](https://github.com/distronode-corporation/.github/blob/main/GOVERNANCE.md).

## Before you start

- **Look for an existing issue.** If there is none, open one for anything bigger than a small
  fix, so the approach can be agreed before you write the code. Issues labelled
  `good first issue` are small and well scoped; `help wanted` issues are bigger but well
  defined.
- **Claim an issue before you start.** Comment on it, so two people do not do the same work;
  a maintainer will assign it to you.
- **Read the repository's README.** It says what the project does, how to build it and how to
  run its tests.

## What to expect

Unless a repository's own CONTRIBUTING.md says otherwise, a maintainer gives a first reply to a
new issue or pull request within 5 calendar days, and reviews a pull request again within 5
calendar days of each push that answers the review. Our target for both is 2 business days. If
you have heard nothing after 5 days, a comment on the thread is welcome. Security reports
follow the separate times in
[SECURITY.md](https://github.com/distronode-corporation/.github/blob/main/SECURITY.md).

## Principles

- **New behaviour comes with tests.** A pull request that adds or changes functionality adds
  tests for it, and a bug fix adds a test that fails without the fix.
- **Documentation moves with the code.** If you change behaviour the README or other docs
  describe, change them in the same pull request.
- **Fail closed.** When a check cannot be completed, refuse rather than guess.
- **No secrets, no real data.** Never put real customer data, real phone numbers, keys,
  tokens or secrets in code, tests, issues or pull requests. Use placeholder values (555
  numbers, `example.test` hosts, values marked "not a secret").
- **Plain writing.** No em dashes; a colon, a comma or two sentences instead. Many
  repositories here check this in CI.

## Commits and pull requests

- One change per pull request, with its tests and docs.
- Run the repository's own checks locally before you push (its README or CI workflow lists
  them). Every required CI check must pass on the latest commit.
- Say what changed, why, and how you tested it. The pull request template has the outline.
- Every review thread must be resolved before a merge, and a code owner approves the final
  commit. An automated AI reviewer (cubic or CodeRabbit) also reads it first.
- If the repository has a CHANGELOG.md, add a line under "Unreleased".

By contributing you agree that your contribution is licensed under the repository's own
licence, as its LICENSE file states. For the Apache-2.0 projects, which are nearly all of
them, that is what section 5 of the Apache License describes. There is no contributor licence
agreement.

## Sign-off (Developer Certificate of Origin)

Every commit in a pull request must be signed off. The sign-off is your statement, under the
[Developer Certificate of Origin 1.1](https://developercertificate.org/), that you wrote the
change or otherwise have the right to submit it under the repository's licence. It is a
trailer at the end of the commit message naming the commit's author:

```text
Signed-off-by: Your Name <you@example.com>
```

The sign-off must match the commit author's name and email exactly, apart from letter case.
A plain `git commit -s` (or `--signoff`) writes it from your git `user.name` and `user.email`,
so it matches when those are the author's; when they differ (a laptop's default address,
say), the `dco` check fails. Each repository's `DCO` check lists any commit without a
matching sign-off, and a pull request cannot merge until it passes.

To fix your own commits, first set `user.name` and `user.email` to the name and address you
want on them, then:

- **The last commit, when it is the only one without a sign-off:**
  `git commit --amend --no-edit --allow-empty -s --reset-author`, then
  `git push --force-with-lease`.
- **Several commits, all of them yours:** where `<base>` is the base commit the failed check
  prints, and with `<repository>` replaced by the repository's name, run
  `git fetch https://github.com/distronode-corporation/<repository>.git <base>` (with
  `--unshallow` after `fetch` if your clone is shallow), then
  `git rebase --reapply-cherry-picks --empty=keep --exec 'git commit --amend --no-edit --allow-empty -s --reset-author' <base>`,
  check the result, then `git push --force-with-lease`. The rebase keeps a commit even when
  its patch is already upstream, and resets the author of every commit it replays, so never
  run it over someone else's commit. When the authors are already right,
  `git rebase --reapply-cherry-picks --empty=keep --signoff <base>` is enough. A rebase
  leaves out merge commits, so a change made only inside a merge commit is dropped; a plain
  GitHub "Update branch" merge needs no sign-off and is skipped by the check.

Only the commit's author can sign it off. If a pull request carries someone else's commit
without a sign-off, ask them to add one rather than adding your own. Dependabot's commits in
its own pull requests are exempt. GitHub signs off a commit made in its web editor only in a
repository that requires sign-off on web-based commits: the organization and every repository
in it do, but a fork has its own setting, so a web-editor commit in your fork may need a
sign-off added as above. Like the DCO itself, the check reads the identities recorded in the
commits; it records a statement, it does not prove one. Earlier history is not rewritten.

## Questions and bugs

Open an issue in the repository, through the issue form it offers; see
[SUPPORT.md](https://github.com/distronode-corporation/.github/blob/main/SUPPORT.md). For a
bug, say what you ran (the version or commit, and your platform), what happened and what you
expected. Issues and their answers stay public, so the same rule as for code applies: no real
customer data, phone numbers, keys or secrets.

For anything security-relevant, do not open an issue. See
[SECURITY.md](https://github.com/distronode-corporation/.github/blob/main/SECURITY.md).

## Code of conduct

Every project here follows the
[Contributor Covenant](https://github.com/distronode-corporation/.github/blob/main/CODE_OF_CONDUCT.md).
Report a breach to opensource@distronode.com.
