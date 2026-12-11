"""Recovery: what the next command does with an install or rollback that a crash left open.

The crashes are faults injected into one run of the tool in this process.
"""

import json
import sys
import unittest
from pathlib import Path

from . import harness  # puts scripts on sys.path, so that the tool can be imported by name

import skill_update.install

MODULE = "skill_update.install."


class Crash(Exception):
    """Stands in for a process that dies at this point."""


def broken_after(name: str, allowed: int):
    """A stand-in for the function `name` that lets `allowed` calls through, then raises as a crash would."""
    module, attribute = name.rsplit(".", 1)
    real = getattr(sys.modules[module], attribute)
    left = [allowed]

    def stand_in(*args, **kwargs):
        if left[0] <= 0:
            raise Crash(name)
        left[0] -= 1
        return real(*args, **kwargs)
    return stand_in


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)
        self.view = self.box.ready()
        self.id = self.view["candidate_id"]
        self.candidate = Path(self.view["root"])
        self.target = self.box.home / ".codex/skills/demo"
        self.before = self.box.marks(self.target)
        self.after = self.box.marks(self.candidate / "files")
        self.install = ("install", self.id, "--target", str(self.target), "--authorized-by", "owner", "--confirm", self.id)
        self.rollback = ("rollback", "--target", str(self.target), "--authorized-by", "owner")

    def crash(self, *args, patch) -> None:
        result = self.box.in_process(*args, patch=patch)
        self.assertEqual(result.code, 1, result)
        self.assertIn("Crash", result.err)

    def states(self) -> list:
        return [record["state"] for record in self.box.records()]

    def events(self) -> list:
        lines = (self.box.state / "logs/skill-update.jsonl").read_text(encoding="utf-8").splitlines()
        return [json.loads(line)["event"] for line in lines]

    def test_crash_before_the_swap_leaves_the_target_alone_and_the_install_is_abandoned(self):
        self.crash(*self.install, patch={MODULE + "exchange": broken_after(MODULE + "exchange", 0)})
        self.assertEqual(self.box.marks(self.target), self.before)
        self.assertEqual(self.states(), ["backed-up"])
        abandoned, = self.box.records()
        self.assertEqual(self.box.marks(self.box.state / "backups" / abandoned["install_id"] / "before"), self.before)

        result = self.box.run(*self.install)
        self.assertEqual(result.code, 0, result)
        self.assertIn("中断", result.err)
        self.assertEqual(self.states(), ["abandoned", "installed"])
        self.assertEqual(self.box.marks(self.target), self.after)
        self.assertEqual(self.box.leftovers(self.target), [])

    def test_crash_after_the_swap_is_completed_by_the_next_command(self):
        self.crash(*self.install, patch={MODULE + "finalize": broken_after(MODULE + "finalize", 0)})
        self.assertEqual(self.box.marks(self.target), self.after)
        self.assertEqual(self.states(), ["backed-up"])

        result = self.box.run(*self.rollback)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.states(), ["rolled-back"])
        self.assertEqual(self.box.marks(self.target), self.before)
        self.assertEqual((self.events().count("install"), self.events().count("rollback")), (1, 1))

    def test_crash_between_the_renames_of_a_swap(self):
        patch = {MODULE + "_atomic_exchange": lambda *args: False, "os.rename": broken_after("os.rename", 1)}
        self.crash(*self.install, patch=patch)
        self.assertFalse(self.target.exists())
        self.assertEqual(len(self.box.leftovers(self.target)), 2)
        self.assertIn("swap", self.box.records()[0])

        result = self.box.run(*self.install)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.states(), ["abandoned", "installed"])
        self.assertEqual(self.box.marks(self.target), self.after)
        self.assertEqual(self.box.leftovers(self.target), [])

    def test_crash_after_the_second_rename_of_a_swap(self):
        patch = {MODULE + "_atomic_exchange": lambda *args: False, "os.rename": broken_after("os.rename", 2)}
        self.crash(*self.install, patch=patch)
        self.assertEqual(self.box.marks(self.target), self.after)
        self.assertEqual(len(self.box.leftovers(self.target)), 1)

        result = self.box.run(*self.rollback)
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.states(), ["rolled-back"])
        self.assertEqual(self.box.marks(self.target), self.before)
        self.assertEqual(self.box.leftovers(self.target), [])

    def test_crash_in_a_rollback_is_finished_by_the_next_one(self):
        self.assertEqual(self.box.run(*self.install).code, 0)
        self.crash(*self.rollback, patch={MODULE + "_restore_registry": broken_after(MODULE + "_restore_registry", 0)})
        self.assertEqual(self.box.marks(self.target), self.before)
        self.assertEqual(self.states(), ["installed"])

        again = self.box.run(*self.rollback)
        self.assertEqual((again.code, again.data["state"]), (0, "rolled-back"))
        self.assertEqual(self.states(), ["rolled-back"])
        self.assertIn("补完", again.err)

    def test_crash_in_a_repo_copy_rollback_stores_the_old_baseline_on_recovery(self):
        link = self.box.home / ".agents/skills/demo"
        registry = self.box.registry.read_bytes()
        install = ("install", self.id, "--target", str(link), "--authorized-by", "owner", "--confirm", self.id)
        rollback = ("rollback", "--target", str(link), "--authorized-by", "owner")
        self.assertEqual(self.box.run(*install).data["registry"], "updated")
        self.crash(*rollback, patch={MODULE + "_restore_registry": broken_after(MODULE + "_restore_registry", 0)})
        self.assertEqual(self.states(), ["installed"])

        self.assertEqual(self.box.run(*rollback).code, 0)
        self.assertEqual(self.box.registry.read_bytes(), registry)
        self.assertEqual(self.box.status(), "")

    def test_target_matching_neither_side_needs_a_person(self):
        self.crash(*self.install, patch={MODULE + "finalize": broken_after(MODULE + "finalize", 0)})
        (self.target / "SKILL.md").write_text("edited while the install was open\n", encoding="utf-8")
        edited = self.box.marks(self.target)
        install = self.box.run(*self.install)
        self.assertEqual(install.code, 3)
        self.assertIn("对不上", install.errors()[0])
        self.assertIn("请人工核对", install.errors()[0])
        rollback = self.box.run(*self.rollback)
        self.assertEqual(rollback.code, 3)
        self.assertEqual(self.box.marks(self.target), edited)
        self.assertEqual(self.states(), ["backed-up"])

    def test_crash_while_the_backup_is_written_leaves_nothing_to_resume(self):
        self.crash(*self.install, patch={MODULE + "copy_verified": broken_after(MODULE + "copy_verified", 0)})
        self.assertEqual(self.states(), [])
        self.assertEqual(self.box.marks(self.target), self.before)
        self.assertEqual(self.box.run(*self.install).code, 0)
        self.assertEqual(self.box.marks(self.target), self.after)

    def test_leftover_staging_directories_go_with_the_next_command_on_that_target(self):
        junk = self.target.parent / ".skill-update-demo.deadbeef.new"
        junk.mkdir()
        (junk / "SKILL.md").write_text("half a directory from a crash\n", encoding="utf-8")
        self.assertEqual(self.box.run("check", "demo").code, 0)
        self.assertTrue(junk.exists())

        self.assertEqual(self.box.run(*self.install).code, 0)
        self.assertFalse(junk.exists())
        self.assertEqual(self.box.marks(self.target), self.after)
