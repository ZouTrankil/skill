"""rollback: put back exactly what one install changed, or refuse and say why."""

import json
import shutil
import unittest
from pathlib import Path

from . import harness


class RollbackTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)
        self.view = self.box.ready()
        self.id = self.view["candidate_id"]
        self.target = self.box.home / ".codex/skills/demo"
        self.link = self.box.home / ".agents/skills/demo"

    def install(self, target=None) -> dict:
        target = target or self.target
        result = self.box.run("install", self.id, "--target", str(target), "--authorized-by", "owner", "--confirm", self.id)
        self.assertEqual(result.code, 0, result)
        return result.data

    def rollback(self, target=None, *extra):
        return self.box.run("rollback", "--target", str(target or self.target), "--authorized-by", "owner", *extra)

    def refused(self, result, *words):
        self.assertEqual(result.code, 3, result)
        self.assertIn("回滚已拒绝", result.errors()[0])
        for word in words:
            self.assertIn(word, result.errors()[0])

    def test_restores_the_directory_and_keeps_what_came_after_the_install(self):
        before = self.box.marks(self.target)
        data = self.install()
        installed = self.box.marks(self.target)
        (self.target / "added-later.txt").write_text("written after the install\n", encoding="utf-8")
        result = self.rollback()
        self.assertEqual(result.code, 0, result)
        self.assertEqual((result.data["state"], result.data["install_id"]), ("rolled-back", data["install_id"]))
        later = self.box.marks(self.target)["added-later.txt"]
        self.assertEqual(self.box.marks(self.target), {**before, "added-later.txt": later})
        backup = Path(data["backup"])
        self.assertEqual(self.box.marks(backup / "before"), before)
        self.assertEqual(self.box.marks(backup / "rolled_back"), {**installed, "added-later.txt": later})
        self.assertEqual(self.box.leftovers(self.target), [])
        self.assertEqual([record["state"] for record in self.box.records()], ["rolled-back"])
        events = [json.loads(line)["event"] for line in (self.box.state / "logs/skill-update.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(events[-2:], ["install", "rollback"])

    def test_repeating_the_rollback_changes_nothing(self):
        self.install()
        self.assertEqual(self.rollback().code, 0)
        marks = self.box.marks(self.target)
        again = self.rollback()
        self.assertEqual((again.code, again.data["state"]), (0, "rolled-back"))
        self.assertEqual(self.box.marks(self.target), marks)
        self.assertEqual(len(self.box.records()), 1)

    def test_refuses_when_an_installed_file_was_edited_after_the_install(self):
        self.install()
        (self.target / "SKILL.md").write_text("edited after the install\n", encoding="utf-8")
        before = self.box.marks(self.target)
        self.refused(self.rollback(), "又被改动", "改动: SKILL.md", "备份保留在")
        self.assertEqual(self.box.marks(self.target), before)
        self.assertEqual([record["state"] for record in self.box.records()], ["installed"])

    def test_refuses_when_an_installed_file_is_missing(self):
        self.install()
        (self.target / "scripts/moved.txt").unlink()
        self.refused(self.rollback(), "缺少: scripts/moved.txt")
        self.assertFalse((self.target / "scripts/moved.txt").exists())

    def test_refuses_when_a_file_the_install_removed_came_back_with_other_content(self):
        self.install()
        removed = self.target / "references/old.md"
        removed.parent.mkdir(parents=True, exist_ok=True)
        removed.write_text("something else\n", encoding="utf-8")
        self.refused(self.rollback(), "又出现了别的内容", "references/old.md")
        self.assertEqual(removed.read_text(encoding="utf-8"), "something else\n")
        removed.write_text("old reference\n", encoding="utf-8")
        self.assertEqual(self.rollback().code, 0)

    def test_refuses_when_the_backup_no_longer_matches_the_record(self):
        data = self.install()
        backup = Path(data["backup"])
        (backup / "before/SKILL.md").write_text("damaged\n", encoding="utf-8")
        self.refused(self.rollback(), "不一致")
        shutil.rmtree(str(backup / "before"))
        self.refused(self.rollback(), "不一致")
        self.assertEqual([record["state"] for record in self.box.records()], ["installed"])

    def test_repo_copy_rollback_restores_the_files_and_the_baseline(self):
        registry, marks = self.box.registry.read_bytes(), self.box.marks(self.box.repo / harness.DEMO_DIR)
        self.assertEqual(self.install(self.link)["registry"], "updated")
        result = self.rollback(self.link)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(result.data["registry"], "restored")
        self.assertEqual(self.box.marks(self.box.repo / harness.DEMO_DIR), marks)
        self.assertEqual(self.box.registry.read_bytes(), registry)
        self.assertEqual(self.box.status(), "")
        self.assertEqual(self.box.run("check", "demo").data["skills"][0]["status"], "update_available")

    def test_baseline_changed_in_between_is_left_alone_and_reported(self):
        self.install(self.link)
        registry = json.loads(self.box.registry.read_text(encoding="utf-8"))
        next(entry for entry in registry["skills"] if entry["name"] == "demo")["baseline"]["ref"] = "v0.9.0"
        self.box.registry.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
        edited = self.box.registry.read_bytes()
        result = self.rollback(self.link)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(result.data["registry"], "skipped")
        self.assertIn("没有覆盖", result.err)
        self.assertEqual(self.box.registry.read_bytes(), edited)
        self.assertNotIn(" M .agents/skills/demo/SKILL.md", self.box.status())

    def test_needs_an_author_and_knows_only_its_own_installs(self):
        self.install()
        result = self.box.run("rollback", "--target", str(self.target))
        self.assertEqual(result.code, 2)
        self.refused(self.rollback(self.target, "--install-id", "19700101T000000Z-000000"), "这条安装记录")
        self.assertEqual(self.box.run("rollback", "--target", str(self.target), "--authorized-by", "owner").code, 0)
        other = self.box.home / "nowhere"
        result = self.box.run("rollback", "--target", str(other), "--authorized-by", "owner")
        self.assertEqual(result.code, 3)
        self.assertIn("回滚已拒绝", result.errors()[0])
        self.assertFalse(other.exists())
