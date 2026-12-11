"""One run against the real registry, the real repository copy and the real upstreams.

Opt in with SKILL_UPDATE_TEST_REAL_UPSTREAM=1: it needs the network. Point
SKILL_UPDATE_TEST_UPSTREAM_CACHE at a state directory to reuse its upstream
cache and stay offline. The repository and the installed skills are only read;
everything the tool writes goes to a temporary state directory.
"""

import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from . import harness

REAL = os.environ.get("SKILL_UPDATE_TEST_REAL_UPSTREAM") == "1"
CACHE = os.environ.get("SKILL_UPDATE_TEST_UPSTREAM_CACHE")


@unittest.skipUnless(REAL, "set SKILL_UPDATE_TEST_REAL_UPSTREAM=1 to run against the real upstreams")
class RealUpstreamTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = Path(harness.tempfile.mkdtemp(prefix="skill-update-real-")).resolve()
        cls.state, cls.home = cls.work / "state", cls.work / "home"
        cls.home.mkdir()
        if CACHE:
            shutil.copytree(str(Path(CACHE).expanduser() / "upstream"), str(cls.state / "upstream"))
        cls.repo = harness.SCRIPTS.parent
        cls.status = subprocess.run(["git", "status", "--porcelain"], cwd=str(cls.repo), stdout=subprocess.PIPE).stdout

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(str(cls.work), ignore_errors=True)

    def run_tool(self, *args) -> harness.Result:
        argv = [os.environ.get("SKILL_UPDATE_PYTHON", "python3"), str(harness.LAUNCHER), "--repo", str(self.repo),
                "--home", str(self.state), "--entry-root", str(self.home), "--json"]
        if CACHE:
            argv.append("--offline")
        done = subprocess.run(argv + list(args), cwd=str(self.work), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              timeout=1800)
        return harness.Result(done.returncode, done.stdout, done.stderr)

    def external(self, result) -> dict:
        return {skill["name"]: skill for skill in result.data["skills"] if skill["origin"] == "external"}

    def test_1_check_reports_every_registered_skill_without_errors(self):
        result = self.run_tool("check")
        self.assertEqual(result.code, 0, result.out[-600:] + result.err[-600:])
        self.assertEqual(result.data["errors"], [])
        skills = self.external(result)
        self.assertEqual(sorted(skills), ["aihot", "answer-me-with-html", "notebooklm"])
        for name, skill in skills.items():
            self.assertIn(skill["status"], ("update_available", "up_to_date"), name)
            self.assertTrue(skill["upstream"]["latest_release"], name)
            self.assertEqual(skill["warnings"], [], name)
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=str(self.repo), stdout=subprocess.PIPE).stdout,
                         self.status)
        (self.work / "check.json").write_text(result.out, encoding="utf-8")

    def test_2_candidates_wait_outside_the_repository(self):
        for name in ("answer-me-with-html", "aihot"):
            result = self.run_tool("candidate", name)
            self.assertEqual(result.code, 0, result.out[-600:] + result.err[-600:])
            root = Path(result.data["root"])
            self.assertEqual(root.parent, self.state / "staging" / name)
            for file in ("report.md", "changes.diff", "adjustments.diff", "manifest.json", "files/SKILL.md"):
                self.assertTrue((root / file).is_file(), file)
            self.assertNotEqual(result.data["license"]["status"], "missing")
        aihot = self.run_tool("candidate", "aihot").data
        self.assertEqual((aihot["status"], aihot["upstream"]["ref"]), ("clean", "current"))

    def test_3_repository_copy_of_answer_me_with_html_renders_without_a_byline(self):
        result = self.run_tool("verify", "answer-me-with-html")
        self.assertEqual(result.code, 0, result.err[-600:])
        self.assertEqual(result.data["findings"], [])
