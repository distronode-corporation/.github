"""Which files of a merge commit differ from the merge that git makes by itself.

GitHub's API does not answer that, so git does: `git merge-tree` merges the two parents, in
their order, and the tree it makes is compared with the commit's own. It runs in a bare
clone without file contents (git fetches the few it needs), in a temporary folder, made
only when a merge has to be looked at. Everything read is public: git gets no token, no
checkout is made, and no configuration or attribute file, the machine's, the user's or the
repository's, has a say in the merge.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
SHA = re.compile(r"[0-9a-f]{40}")
CALL_SECONDS = 30
# For all the merges of one pass: the job has five minutes.
ALL_SECONDS = 120


class Unknown(Exception):
    pass


class Merges:
    def __init__(self, home: str) -> None:
        """`home` is what comes before a repository's name in its address."""
        self.home = home
        self.folder: tempfile.TemporaryDirectory[str] | None = None
        self.clones: dict[str, str] = {}
        self.known: dict[tuple[str, str], list[str]] = {}
        self.spent = 0.0

    def close(self) -> None:
        if self.folder:
            self.folder.cleanup()

    def _git(self, *args: str, ok: tuple[int, ...] = (0,)) -> str:
        assert self.folder
        left = ALL_SECONDS - self.spent
        if left <= 0:
            raise Unknown("no time left in this pass")
        env = {"PATH": os.environ.get("PATH", ""), "HOME": self.folder.name, "XDG_CONFIG_HOME": self.folder.name, "LC_ALL": "C",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
               "GIT_NO_REPLACE_OBJECTS": "1"}
        start = time.monotonic()
        try:
            done = subprocess.run(["git", f"--attr-source={EMPTY_TREE}", "-c", "gc.auto=0", "-c", "maintenance.auto=false", *args], cwd=self.folder.name, env=env, stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=min(CALL_SECONDS, left))
        except (subprocess.TimeoutExpired, OSError) as e:
            raise Unknown(f"git {type(e).__name__}") from None
        finally:
            self.spent += time.monotonic() - start
        if done.returncode not in ok:
            raise Unknown(f"git exit status {done.returncode}")
        return done.stdout.decode("utf-8", "surrogateescape")

    def _clone(self, repo: str) -> str:
        if repo not in self.clones:
            self.folder = self.folder or tempfile.TemporaryDirectory(prefix="review-router-")
            path = tempfile.mkdtemp(suffix=".git", dir=self.folder.name)
            self._git("clone", "--quiet", "--bare", "--single-branch", "--filter=blob:none", "--template=", f"{self.home}/{repo}.git", path)
            self.clones[repo] = path
        return self.clones[repo]

    def changed(self, repo: str, commit: str) -> list[str]:
        """The files in which this merge is not git's own; none when it is. Raises Unknown
        for everything that is not a clear answer."""
        if not SHA.fullmatch(commit) or not re.fullmatch(r"[\w.-]+", repo):
            raise Unknown("not a commit")
        if (repo, commit) not in self.known:
            path = self._clone(repo)
            self._git("-C", path, "fetch", "--quiet", "--filter=blob:none", "origin", commit)
            *parents, tree = self._git("-C", path, "show", "-s", "--format=%P %T", commit).split()
            if len(parents) != 2:
                raise Unknown(f"{len(parents)} parents")
            # 1: with conflicts, which are in the tree as git leaves them.
            made = self._git("-C", path, "merge-tree", "--write-tree", "--no-messages", *parents, ok=(0, 1)).split("\n")[0]
            if not SHA.fullmatch(made):
                raise Unknown("no tree")
            names = self._git("-C", path, "diff-tree", "-r", "-z", "--name-only", made, tree) if made != tree else ""
            self.known[(repo, commit)] = [n for n in names.split("\0") if n]
        return self.known[(repo, commit)]
