"""install: only with a named author and a settled candidate, after a verified backup, never into the wrong place."""

import json
import subprocess
from datetime import datetime
import unittest
from pathlib import Path

from . import harness
from .harness import FEED_LOCAL


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)
        self.view = self.box.ready()
        self.id = self.view["candidate_id"]
        self.candidate = Path(self.view["root"])
        self.target = self.box.home / ".codex/skills/demo"

    def install(self, target=None, candidate=None, *extra):
        candidate = candidate or self.id
        return self.box.run("install", candidate, "--target", str(target or self.target), "--authorized-by", "owner",
                            "--confirm", candidate, *extra)

    def refused(self, result, *words):
        self.assertEqual(result.code, 3, result)
        self.assertIn("安装已拒绝", result.errors()[0])
        for word in words:
            self.assertIn(word, result.errors()[0])
        self.assertFalse((self.box.state / "backups").exists())
        self.assertEqual(self.box.leftovers(self.target), [])

    def test_needs_a_target_an_author_and_the_candidate_id(self):
        argv = [argument for argument in self.box.argv("install", self.id, "--target", str(self.target), "--authorized-by", "owner",
                                                         "--confirm", self.id) if argument != "--json"]
        for flag in ("--target", "--authorized-by", "--confirm"):
            without = list(argv)
            del without[without.index(flag):without.index(flag) + 2]
            done = subprocess.run(without, env=self.box.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(done.returncode, 2, flag)
            self.assertIn(flag, done.stderr.decode("utf-8"))
        untouched = self.box.marks(self.target)
        self.assertEqual([path for path in untouched], harness.ENTRY_FILES)

    def test_refuses_a_confirmation_that_names_another_candidate(self):
        result = self.box.run("install", self.id, "--target", str(self.target), "--authorized-by", "owner",
                              "--confirm", "00000000-000000-v0.0.0-000000")
        self.refused(result, "--confirm", self.id)

    def test_refuses_a_candidate_with_open_conflicts_or_without_a_passing_check(self):
        view = self.box.candidate()
        self.refused(self.install(candidate=view["candidate_id"]), "3 处冲突未处理")
        self.box.resolve(view["candidate_id"], "--take-suggested")
        self.refused(self.install(candidate=view["candidate_id"]), "先校验")

    def test_refuses_targets_that_are_not_a_recorded_skill_copy(self):
        late = self.box.home / "late-copy"
        late.mkdir()
        (late / "SKILL.md").write_text(FEED_LOCAL, encoding="utf-8")
        targets = {
            "missing directory": self.box.home / "nowhere",
            "directory without SKILL.md": self.box.home,
            "repository root": self.box.repo,
            "parent of the repository": self.box.repo.parent,
            "state directory": self.box.state,
            "candidate directory": self.candidate,
            "copy made after the candidate": late,
            "another skill": self.box.entry("feed"),
        }
        for name, target in targets.items():
            result = self.install(target)
            self.assertEqual(result.code, 3, name)
            self.assertIn("安装已拒绝", result.errors()[0], name)
        self.assertIn("不是现存目录", self.install(self.box.home / "nowhere").errors()[0])
        self.assertFalse((self.box.state / "backups").exists())
        self.assertEqual(sorted(self.box.marks(late)), ["SKILL.md"])

    def test_refuses_a_target_changed_since_the_candidate_was_made(self):
        (self.target / "SKILL.md").write_text("edited elsewhere\n", encoding="utf-8")
        (self.target / "extra.md").write_text("new\n", encoding="utf-8")
        before = self.box.marks(self.target)
        result = self.install()
        self.assertEqual(result.code, 3)
        for word in ("被改动过", "改动: SKILL.md", "多出: extra.md"):
            self.assertIn(word, result.errors()[0])
        self.assertEqual(self.box.marks(self.target), before)
        self.assertFalse((self.box.state / "backups").exists())

    def test_replaces_the_skill_files_and_keeps_what_is_not_the_skill_s(self):
        (self.target / "owner-notes.txt").write_text("mine\n", encoding="utf-8")
        (self.target / "cache").mkdir()
        (self.target / "cache/keep.txt").write_text("cache\n", encoding="utf-8")
        self.view = self.box.ready()
        self.id = self.view["candidate_id"]
        before = self.box.marks(self.target)
        result = self.install()
        self.assertEqual(result.code, 0, result)
        expected = {**self.box.marks(self.candidate / "files"), **{path: before[path] for path in ("owner-notes.txt", "cache/keep.txt")}}
        self.assertEqual(self.box.marks(self.target), expected)
        self.assertNotIn("references/old.md", expected)
        self.assertEqual((result.data["state"], result.data["files_written"], result.data["files_preserved"]), ("installed", 5, 2))
        self.assertEqual((result.data["authorized_by"], result.data["registry"], result.data["upstream"]["ref"]), ("owner", "not-repo-copy", "v1.1.0"))
        record, = self.box.records()
        self.assertEqual((record["state"], record["before"], record["after"]), ("installed", before, self.box.marks(self.candidate / "files")))
        backup = Path(result.data["backup"])
        self.assertEqual(self.box.marks(backup / "before"), before)
        self.assertEqual(self.box.leftovers(self.target), [])
        events = [json.loads(line) for line in (self.box.state / "logs/skill-update.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(item["event"], item.get("install_id")) for item in events][-1], ("install", record["install_id"]))

    def test_refuses_to_overwrite_a_file_that_is_not_the_skill_s(self):
        (self.target / "references/new.md").write_text("the owner's own file\n", encoding="utf-8")
        self.view = self.box.ready()
        self.id = self.view["candidate_id"]
        before = self.box.marks(self.target)
        result = self.install()
        self.refused(result, "同名", "references/new.md")
        self.assertEqual(self.box.marks(self.target), before)

    def test_repo_copy_install_updates_the_baseline_and_leaves_the_rest_of_the_repository_alone(self):
        link = self.box.home / ".agents/skills/demo"
        repo_copy = self.box.repo / harness.DEMO_DIR
        other_skill = self.box.marks(self.box.repo / harness.FEED_DIR)
        result = self.install(link)
        self.assertEqual(result.code, 0, result)
        self.assertEqual((result.data["registry"], result.data["files_preserved"]), ("updated", 1))
        self.assertEqual(Path(result.data["target"]), repo_copy.resolve())
        tracked = self.box.marks(repo_copy)
        del tracked[".demo-state.json"]
        self.assertEqual(tracked, self.box.marks(self.candidate / "files"))
        self.assertEqual((repo_copy / ".demo-state.json").read_text(encoding="utf-8"), '{"runs": 3}\n')
        self.assertEqual(set(self.box.status().splitlines()), {
            "M .agents/skills/demo/SKILL.md", " D .agents/skills/demo/references/old.md",
            " M .agents/skills/demo/scripts/moved.txt", "?? .agents/skills/demo/references/new.md",
            " M scripts/skill_update/registry.json"})
        self.assertEqual(self.box.marks(self.box.repo / harness.FEED_DIR), other_skill)
        registry = json.loads(self.box.registry.read_text(encoding="utf-8"))
        demo = next(entry for entry in registry["skills"] if entry["name"] == "demo")
        self.assertEqual(demo["baseline"]["ref"], "v1.1.0")
        content = lambda marks: {path: (item["mode"], item["sha256"]) for path, item in marks.items()}
        self.assertEqual(content(demo["baseline"]["files"]), content(self.box.marks(self.candidate / "sources/theirs")))
        check = self.box.run("check", "demo")
        self.assertEqual(check.data["skills"][0]["status"], "up_to_date")
        self.assertEqual(check.data["skills"][0]["local"]["stale_declarations"], ["scripts/moved.txt"])

    def test_two_installs_inside_one_second_keep_their_order(self):
        """A crash and its retry can fall into the same second. The later install is still the one a rollback takes."""
        class Clock:
            """A millisecond later each time the tool asks for the time."""
            ticks = 0

            @classmethod
            def now(cls, tz):
                cls.ticks += 1
                return datetime(2026, 12, 3, 9, 30, 0, cls.ticks * 1000, tzinfo=tz)

        patch = {"skill_update.install.datetime": Clock}
        install = ("install", self.id, "--target", str(self.target), "--authorized-by", "owner", "--confirm", self.id)
        rollback = ("rollback", "--target", str(self.target), "--authorized-by", "owner")
        self.assertEqual(self.box.in_process(*install, patch=patch).code, 0)
        first = self.box.records()[0]["install_id"]
        self.assertEqual(self.box.run(*rollback).code, 0)
        self.assertEqual(self.box.in_process(*install, patch=patch).code, 0)
        first_again, second = self.box.records()
        self.assertEqual((first_again["install_id"][:15], second["install_id"][:15]), (first[:15], first[:15]))
        self.assertLess(first, second["install_id"])
        self.assertEqual([record["state"] for record in self.box.records()], ["rolled-back", "installed"])

        undone = self.box.run(*rollback)
        self.assertEqual((undone.code, undone.data["install_id"]), (0, second["install_id"]))

    def test_machine_entry_install_leaves_the_registry_and_the_repository_alone(self):
        registry, status = self.box.registry.read_bytes(), self.box.status()
        result = self.install()
        self.assertEqual(result.code, 0, result)
        self.assertEqual(result.data["registry"], "not-repo-copy")
        self.assertEqual(self.box.registry.read_bytes(), registry)
        self.assertEqual(self.box.status(), status)
