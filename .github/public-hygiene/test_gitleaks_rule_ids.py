"""Tests for gitleaks_rule_ids.py and the list it generates: the committed list matches
the gitleaks the organization pins, every id in it passes `secret-name-gsm` where it would
otherwise fire, and a secret-style name that is not a gitleaks id still fires.

    python3 -m unittest discover -s .github/public-hygiene -t .github/public-hygiene
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gitleaks_rule_ids  # noqa: E402
import rules  # noqa: E402

CHECK_YML = Path(__file__).resolve().parent.parent / "workflows" / "check.yml"
CONFIG = b"""
title = "fixture"
[[rules]]
id = "zz-vendor-api-token"
regex = '''x'''
[[rules]]
id = "aa-vendor-client-secret"
regex = '''y'''
"""


def committed_ids() -> list[str]:
    text = gitleaks_rule_ids.OUTPUT.read_text(encoding="utf-8")
    return [line for line in text.splitlines() if line and not line.startswith("#")]


class CommittedList(unittest.TestCase):
    def test_ids_are_sorted_unique_kebab_names(self) -> None:
        ids = committed_ids()
        self.assertGreater(len(ids), 100)
        self.assertEqual(ids, sorted(set(ids)))
        for rule_id in ids:
            self.assertIsNotNone(gitleaks_rule_ids.RULE_ID_RE.fullmatch(rule_id), rule_id)

    def test_header_names_its_source(self) -> None:
        text = gitleaks_rule_ids.OUTPUT.read_text(encoding="utf-8")
        version = gitleaks_rule_ids.header_version(text)
        self.assertIsNotNone(gitleaks_rule_ids.VERSION_RE.fullmatch(version), version)
        self.assertIn(f"# source: {gitleaks_rule_ids.SOURCE_URL.format(version=version)}\n", text)
        self.assertRegex(text, r"(?m)^# sha256: [0-9a-f]{64}$")

    def test_rules_loads_the_committed_list(self) -> None:
        self.assertEqual(rules.GITLEAKS_RULE_IDS, frozenset(committed_ids()))
        self.assertEqual(rules.load_gitleaks_rule_ids(Path("/nonexistent/ids.txt")), frozenset())

    # A caller checks out `.github/public-hygiene` alone, without the workflows; this runs
    # in this repository's own CI.
    @unittest.skipUnless(CHECK_YML.exists(), "needs check.yml")
    def test_version_is_the_one_check_yml_pins(self) -> None:
        pinned = re.findall(r"gitleaks/v8@v(\S+)", CHECK_YML.read_text(encoding="utf-8"))
        self.assertEqual(len(pinned), 1)
        text = gitleaks_rule_ids.OUTPUT.read_text(encoding="utf-8")
        self.assertEqual(gitleaks_rule_ids.header_version(text), pinned[0], "regenerate with gitleaks_rule_ids.py")


class SecretNameGsm(unittest.TestCase):
    def test_every_gitleaks_id_called_a_secret_stays_quiet(self) -> None:
        for rule_id in committed_ids():
            for text in (
                f"detected a token-like secret (rule: {rule_id})",
                f"Secret Manager: gitleaks rule `{rule_id}` matched a fixture.",
            ):
                with self.subTest(text=text):
                    self.assertNotIn("secret-name-gsm", rules.rule_ids(text))

    def test_the_same_positions_still_fire_for_other_names(self) -> None:
        # Each id that the kebab shape matches, made into a name gitleaks does not use.
        shaped = [rule_id for rule_id in committed_ids() if rules.SECRET_NAME_KEBAB.fullmatch(rule_id)]
        self.assertGreater(len(shaped), 50)
        for rule_id in shaped:
            name = "zz-" + rule_id
            self.assertNotIn(name, rules.GITLEAKS_RULE_IDS)
            for text in (
                f"detected a token-like secret (rule: {name})",
                f"Secret Manager: gitleaks rule `{name}` matched a fixture.",
            ):
                with self.subTest(text=text):
                    self.assertIn("secret-name-gsm", rules.rule_ids(text))


class Generator(unittest.TestCase):
    def test_render(self) -> None:
        text = gitleaks_rule_ids.render(CONFIG, "8.0.1")
        self.assertEqual(
            text.splitlines()[2:],
            [
                "# version: 8.0.1",
                "# source: https://raw.githubusercontent.com/gitleaks/gitleaks/v8.0.1/config/gitleaks.toml",
                f"# sha256: {hashlib.sha256(CONFIG).hexdigest()}",
                "aa-vendor-client-secret",
                "zz-vendor-api-token",
            ],
        )
        self.assertEqual(gitleaks_rule_ids.header_version(text), "8.0.1")
        self.assertEqual(gitleaks_rule_ids.header_version("no header"), "")

    def test_render_refuses_what_is_not_a_rule_list(self) -> None:
        with self.assertRaises(ValueError):
            gitleaks_rule_ids.render(CONFIG, "latest")
        with self.assertRaises(ValueError):
            gitleaks_rule_ids.render(b'title = "empty"\n', "8.0.1")
        with self.assertRaises(ValueError):
            gitleaks_rule_ids.render(b'[[rules]]\nid = "Not Kebab"\n', "8.0.1")

    def test_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "gitleaks.toml"
            source.write_bytes(CONFIG)
            out = Path(tmp) / "ids.txt"
            with mock.patch.object(gitleaks_rule_ids, "OUTPUT", out), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(gitleaks_rule_ids._main(["8.0.1", "--source", str(source)]), 0)
            self.assertEqual(out.read_text(encoding="utf-8"), gitleaks_rule_ids.render(CONFIG, "8.0.1"))
            # Without --source it fetches the tagged config; no network here.
            with mock.patch.object(gitleaks_rule_ids, "OUTPUT", out), mock.patch.object(gitleaks_rule_ids, "fetch", return_value=CONFIG) as fetch, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(gitleaks_rule_ids._main(["8.0.2"]), 0)
            fetch.assert_called_once_with("8.0.2")
            self.assertEqual(gitleaks_rule_ids.header_version(out.read_text(encoding="utf-8")), "8.0.2")
            # An empty or rule-less source is refused, and never replaced by a fetch.
            empty = Path(tmp) / "empty.toml"
            empty.write_bytes(b"")
            before = out.read_bytes()
            with mock.patch.object(gitleaks_rule_ids, "OUTPUT", out), mock.patch.object(gitleaks_rule_ids, "fetch") as fetch, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(gitleaks_rule_ids._main(["8.0.3", "--source", str(empty)]), 2)
            fetch.assert_not_called()
            self.assertEqual(out.read_bytes(), before)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gitleaks_rule_ids._main([]), 2)
            self.assertEqual(gitleaks_rule_ids._main(["main"]), 2)
            self.assertEqual(gitleaks_rule_ids._main(["8.0.1", "--from", "x"]), 2)


if __name__ == "__main__":
    unittest.main()
