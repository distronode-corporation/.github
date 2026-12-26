"""Which changed files a review bot leaves out, by the bots' own configuration.

The rules are read from the organization's central CodeRabbit and cubic configuration on
every pass, so there is no copy here to fall behind. Python's standard library has no YAML
parser; the two files are plain block lists, which `yaml_list` reads. A file or a list
that cannot be read counts as no rules at all: nothing is ignored, so nothing is exempt.
"""

from __future__ import annotations

import re


def yaml_list(text: str, *keys: str) -> list[str]:
    """The block list of scalars at a nested key, e.g. ("reviews", "path_filters")."""
    lines = [(len(raw) - len(raw.lstrip(" ")), raw.strip()) for raw in text.splitlines()
             if raw.strip() and not raw.strip().startswith("#")]
    at, indent = 0, -1
    for key in keys:
        # A direct child of the block found so far: the first deeper line sets its indent.
        child = None
        while at < len(lines):
            level, line = lines[at]
            if level <= indent:
                return []
            child = level if child is None else child
            if level == child and line == f"{key}:":
                break
            at += 1
        else:
            return []
        at, indent = at + 1, lines[at][0]
    items = []
    for level, line in lines[at:]:
        if level < indent or not line.startswith("- "):
            break
        value = line[2:].strip()
        if value[:1] in "\"'" and value[-1:] == value[:1]:
            value = value[1:-1]
        items.append(value)
    return items


def _translate(pattern: str) -> re.Pattern[str]:
    """A glob as a regular expression. Wildcards do not match a name that starts with a
    dot: where a bot is more generous, a file counts as readable, so a bot is asked."""
    if pattern.endswith("/"):
        pattern += "**"
    out, i = "", 0
    while i < len(pattern):
        start = i == 0 or pattern[i - 1] == "/"
        if pattern.startswith("**/", i) and start:
            out, i = out + r"(?:(?!\.)[^/]+/)*", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + (r"(?!\.)" if start else "") + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out)


class Rules:
    """`skips(path)`: whether the bot leaves this file out of a review."""

    def __init__(self, patterns: list[str]) -> None:
        self.patterns = [_translate(p) for p in patterns]

    def skips(self, path: str) -> bool:
        return any(p.fullmatch(path) for p in self.patterns)


def coderabbit_rules(central: str, own: str) -> Rules:
    """CodeRabbit's exclusions: the central file's, plus the repository's own. A repository
    file without `inheritance: true` replaces the central one."""
    inherits = not own.strip() or re.search(r"^inheritance:\s*true\s*(#.*)?$", own, re.M) is not None
    filters = (yaml_list(central, "reviews", "path_filters") if inherits else []) + yaml_list(own, "reviews", "path_filters")
    if any(not f.startswith("!") for f in filters):
        return Rules([])  # an include list: what it leaves out is not worked out here
    return Rules([f[1:] for f in filters])


def cubic_rules(central: str) -> Rules:
    return Rules(yaml_list(central, "reviews", "ignore", "files"))
