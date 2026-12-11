"""Concurrency: one writer per target, and a target that changes under an install is left alone."""

import fcntl
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import skill_update.install

from . import harness

MODULE = "skill_update.install."

HOLD = """import fcntl, os, sys, time
handle = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o644)
fcntl.flock(handle, fcntl.LOCK_EX)
sys.stdout.write("held\\n")
sys.stdout.flush()
time.sleep(120)
"""


def followed_by(name: str, action):
    """A stand-in for the function `name` that runs `action` after the real one, as another writer would."""
    module, attribute = name.rsplit(".", 1)
    real = getattr(sys.modules[module], attribute)

    def stand_in(*args, **kwargs):
        value = real(*args, **kwargs)
        action()
        return value
    return stand_in


def held(lock: Path) -> bool:
    """Whether some process holds the lock on this file."""
    handle = os.open(str(lock), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return True
    finally:
        os.close(handle)
    return False


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)
        self.entry = self.box.home / ".codex/skills/demo"
        self.before = self.box.marks(self.entry)

    def ready(self) -> dict:
        """A settled, verified candidate, made after the entries that exist now."""
        view = self.box.ready()
        self.id, self.candidate = view["candidate_id"], Path(view["root"])
        self.after = self.box.marks(self.candidate / "files")
        return view

    def install(self, target=None, author="owner") -> tuple:
        return ("install", self.id, "--target", str(target or self.entry), "--authorized-by", author, "--confirm", self.id)

    def rollback(self, target=None) -> tuple:
        return ("rollback", "--target", str(target or self.entry), "--authorized-by", "owner")

    def finish(self, processes) -> list:
        """Wait for the processes. Each must have ended with success or a refusal, never with a crash."""
        for process in processes:
            out, err = process.communicate(timeout=300)
            self.assertIn(process.returncode, (0, 3), (process.returncode, out[-300:], err[-300:]))
        return [process.returncode for process in processes]

    def test_another_writer_on_the_same_target_blocks_install_and_rollback(self):
        self.ready()
        lock = self.box.lock_for("target", self.entry.resolve())
        with self.box.holding(lock):
            for args in (self.install(), self.rollback()):
                result = self.box.in_process(*args)
                self.assertEqual(result.code, 3, args[0])
                self.assertIn("另一个进程", result.err)
        self.assertEqual(self.box.marks(self.entry), self.before)
        self.assertEqual(self.box.records(), [])

    def test_another_writer_on_one_target_does_not_block_its_neighbour(self):
        neighbour = self.box.entry(where=".claude/skills")
        self.ready()
        lock = self.box.lock_for("target", self.entry.resolve())
        with self.box.holding(lock):
            result = self.box.in_process(*self.install(neighbour))
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.box.marks(neighbour), self.after)
        self.assertEqual(self.box.marks(self.entry), self.before)

    def test_a_killed_writer_does_not_leave_the_target_locked(self):
        self.ready()
        lock = self.box.lock_for("target", self.entry.resolve())
        holder = subprocess.Popen([sys.executable, "-c", HOLD, str(lock)], stdout=subprocess.PIPE, env=self.box.env)
        self.addCleanup(holder.wait)
        self.assertEqual(holder.stdout.readline(), b"held\n")
        holder.stdout.close()
        self.assertTrue(held(lock))
        self.assertEqual(self.box.run(*self.install()).code, 3)

        holder.kill()
        holder.wait(timeout=30)
        self.assertFalse(held(lock))
        self.assertEqual(self.box.run(*self.install()).code, 0)
        self.assertEqual(self.box.marks(self.entry), self.after)

    def test_parallel_installs_into_one_target_write_it_once(self):
        self.ready()
        processes = [self.box.spawn(*self.install(author=f"owner-{number}")) for number in range(4)]
        codes = self.finish(processes)
        self.assertEqual(codes.count(0), 1, codes)
        self.assertEqual(codes.count(3), 3, codes)
        self.assertEqual(self.box.marks(self.entry), self.after)
        self.assertEqual([record["state"] for record in self.box.records()], ["installed"])
        self.assertEqual(self.box.leftovers(self.entry), [])

    def test_parallel_installs_into_different_targets_both_land(self):
        neighbour = self.box.entry(where=".claude/skills")
        self.ready()
        processes = [self.box.spawn(*self.install(target)) for target in (self.entry, neighbour)]
        self.assertEqual(self.finish(processes), [0, 0])
        self.assertEqual(self.box.marks(self.entry), self.after)
        self.assertEqual(self.box.marks(neighbour), self.after)
        self.assertEqual([record["state"] for record in self.box.records()], ["installed"] * 2)

    def test_target_changed_while_the_backup_is_written_is_not_overwritten(self):
        self.ready()

        def edit():
            (self.entry / "SKILL.md").write_text("written by someone else during the backup\n", encoding="utf-8")

        patch = {MODULE + "copy_verified": followed_by(MODULE + "copy_verified", edit)}
        result = self.box.in_process(*self.install(), patch=patch)
        self.assertEqual(result.code, 3, result)
        self.assertIn("备份期间被别的进程改动", result.err)
        self.assertEqual((self.entry / "SKILL.md").read_text(encoding="utf-8"), "written by someone else during the backup\n")
        self.assertNotIn("references/new.md", self.box.marks(self.entry))
        self.assertEqual(self.box.leftovers(self.entry), [])
        self.assertEqual([record["state"] for record in self.box.records()], ["abandoned"])

        shutil.copy2(str(self.box.repo / harness.DEMO_DIR / "SKILL.md"), str(self.entry / "SKILL.md"))
        self.assertEqual(self.box.marks(self.entry), self.before)
        self.assertEqual(self.box.run(*self.install()).code, 0)
        self.assertEqual(self.box.marks(self.entry), self.after)

    def test_candidate_settled_further_while_it_is_copied_is_not_installed(self):
        self.ready()

        def settle():
            (self.candidate / "files/SKILL.md").write_text("changed by another command\n", encoding="utf-8")

        checked = "skill_update.candidate.check_integrity"
        patch = {checked: followed_by(checked, settle)}  # a settle that lands after the check and before the copy
        result = self.box.in_process(*self.install(), patch=patch)
        self.assertEqual(result.code, 3, result)
        self.assertIn("候选在复制期间被别的命令改动了", result.err)
        self.assertEqual(self.box.marks(self.entry), self.before)
        self.assertEqual(self.box.leftovers(self.entry), [])
        self.assertEqual([record["state"] for record in self.box.records()], ["abandoned"])

    def test_parallel_resolves_of_one_candidate_settle_each_conflict_once(self):
        view = self.box.candidate()
        processes = [self.box.spawn("resolve", view["candidate_id"], "--take-suggested") for _ in range(3)]
        self.assertIn(0, self.finish(processes))
        final = self.box.run("resolve", view["candidate_id"])
        self.assertEqual((final.code, final.data["status"]), (0, "resolved"))
        self.assertEqual(len(final.data["resolutions"]), 3)
        self.assertEqual({item["id"]: item["resolved"]["side"] for item in final.data["conflicts"]},
                         {"c1": "theirs", "c2": "theirs", "c3": "theirs"})
