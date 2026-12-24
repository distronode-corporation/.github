#!/usr/bin/env python3
"""Put one planned pull request back in its repository's merge queue.

    python3 enqueue.py

Run by the `requeue` job of `.github/workflows/queue-watcher.yml`, once per pull request
the watcher planned (queue_watcher.py decides; this only sends). GH_TOKEN is the second
App token, minted just before this step for the pull request's one repository. GitHub
refuses `enqueuePullRequest` to an installation token without Contents: write, so this
token has it; that is why this file makes exactly one call, the mutation, and nothing
else: no read, no comment, no label, no ref.

Environment: GH_TOKEN, OWNER, and REPO, NUMBER, PR_ID, HEAD from the plan entry. Every
value is checked before it is sent; REPO must be in repos.txt. The mutation carries
expectedHeadOid, so GitHub refuses it if the head moved since the watcher checked the
approval.

Exit status: 0 when GitHub queued the pull request, 1 otherwise (with GitHub's error).
"""

from __future__ import annotations

import os
import re
import sys

# python3 -I leaves this file's directory off the path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from queue_watcher import ENQUEUE_MUTATION, ApiError, Http, load_repo_list  # noqa: E402

NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
# A GraphQL node id, new (PR_...) or legacy (base64) format.
NODE_ID = re.compile(r"^[A-Za-z0-9+/=_-]{1,200}$")
SHA = re.compile(r"^[0-9a-f]{40}$")
NUMBER = re.compile(r"^[1-9][0-9]{0,9}$")


def check(env: dict[str, str], listed: list[str]) -> tuple[str, str, str, str]:
    """(owner/repo, number, pull request id, head) from the environment, or ValueError."""
    owner, repo = env.get("OWNER", ""), env.get("REPO", "")
    number, pr_id, head = env.get("NUMBER", ""), env.get("PR_ID", ""), env.get("HEAD", "")
    if not NAME.match(owner) or not NAME.match(repo):
        raise ValueError("bad owner or repository name")
    if repo not in listed:
        raise ValueError(f"{repo} is not in repos.txt")
    if not NUMBER.match(number) or not NODE_ID.match(pr_id) or not SHA.match(head):
        raise ValueError("bad pull request number, id or head")
    return f"{owner}/{repo}", number, pr_id, head


def main(env: dict[str, str], api_for=Http, listed: list[str] | None = None) -> int:
    token = env.get("GH_TOKEN", "")
    if not token:
        print("::error::GH_TOKEN is empty.")
        return 1
    try:
        full, number, pr_id, head = check(env, load_repo_list() if listed is None else listed)
    except ValueError as e:
        print(f"::error::{e}")
        return 1
    try:
        api_for(token).graphql(ENQUEUE_MUTATION, {"id": pr_id, "head": head})
    except ApiError as e:
        print(f"::error::{full}#{number}: GitHub did not accept or confirm the re-queue: {e}")
        return 1
    print(f"{full}#{number}: re-queued at {head[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(dict(os.environ)))
