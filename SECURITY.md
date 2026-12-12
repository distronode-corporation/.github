# Security policy

This is the organization's default security policy, used by every repository here that has
no SECURITY.md of its own. Where a repository has one, that file is the authority for its
scope, its supported versions and what counts as a vulnerability there.

## Reporting a vulnerability

Please report privately, not in a public issue, discussion or pull request.

- **Preferred:** GitHub's private vulnerability reporting. Open the affected repository's
  **Security** tab and choose **Report a vulnerability**, or go to
  `https://github.com/distronode-corporation/REPOSITORY/security/advisories/new`, with
  `REPOSITORY` replaced by the affected repository's name.
- **Fallback:** email **opensource@distronode.com** if you cannot use GitHub.

Include which repository and version, what you did, what happened, and what you expected. A
proof of concept is welcome but not required. Never include a real key, token, password or a
real person's details; if one is part of the problem, say where it appeared, not what it was.

Expect an acknowledgement within a few working days. These are small projects with no paid
bug bounty; what you get is credit for the report, if you want it.

## How a report is handled

The process is the same in every repository here (the organization's
[GOVERNANCE.md](https://github.com/distronode-corporation/.github/blob/main/GOVERNANCE.md#vulnerability-response)):

1. **Acknowledgement** within a few working days.
2. **Assessment** against the repository's SECURITY.md and, where it has one, its security
   model: whether it is in scope, how bad it is, and which versions it affects. You are kept
   informed in the private advisory or by email.
3. **Fix**, developed privately while the report is undisclosed, with a test that fails
   without it, and released as a new version.
4. **Disclosure**: a GitHub security advisory for the repository once the fix is released,
   and an entry in its CHANGELOG.
5. **Credit**: the reporter is named in the advisory and in the changelog entry, unless they
   ask to stay anonymous. Say in the report how you would like to be named.

## Supported versions

Unless a repository's own SECURITY.md says otherwise, only the latest release is supported,
and fixes go into a new release rather than being backported. Reports against the default
branch are welcome too.

## Scope

In scope: the code in this organization's repositories.

Out of scope: any deployment of that code, including a service built on it. Report a problem
with a running service to its operator, through the contact in its own
`/.well-known/security.txt` if it has one. If the cause is in our code, report that here too.
