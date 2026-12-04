"""What an independent review of the tool found, each as a test that failed before the fix.

The review looked at whether a repository copy or an installed entry can be damaged, whether a rollback can be
trusted, and what concurrency protection holds. The crashes are faults injected into one run in this process,
as in test_recovery; everything runs in the throwaway world of the harness.
"""

import json
import os
import shutil
import unittest
from pathlib import Path

from . import harness
from .harness import DEMO_DIR, FEED_DIR
from .test_concurrency import followed_by
from .test_recovery import broken_after

MODULE = "skill_update.install."
AUTHOR = ("--authorized-by", "owner")


class ReviewCase(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)
        self.view = self.box.ready()
        self.id = self.view["candidate_id"]
        self.entry = self.box.home / ".codex/skills/demo"
        self.link = self.box.home / ".agents/skills/demo"  # a link to the repository copy
        self.copy = self.box.repo / DEMO_DIR
        self.before = self.box.marks(self.entry)
        self.registry_before = self.box.registry.read_bytes()

    def install_into(self, target: Path, candidate: str = None, text: bool = False):
        candidate = candidate or self.id
        return self.box.run("install", candidate, "--target", str(target), *AUTHOR, "--confirm", candidate,
                            json_output=not text)

    def rollback(self, target: Path, text: bool = False):
        return self.box.run("rollback", "--target", str(target), *AUTHOR, json_output=not text)

    def crash(self, *args, patch) -> None:
        result = self.box.in_process(*args, patch=patch)
        self.assertEqual(result.code, 1, result)
        self.assertIn("Crash", result.err)

    def registry_lock(self) -> Path:
        return self.box.lock_for("registry", str(self.box.registry.resolve()))

    def states(self) -> list:
        return [record["state"] for record in self.box.records()]

    def next_release(self) -> dict:
        """Publish demo 1.2.0 upstream and settle a candidate for it."""
        self.box.release("v1.2.0", **{"SKILL.md": harness.SKILL_V11.replace("1.1.0", "1.2.0")})
        return self.box.ready()


class RecoveryOrderTests(ReviewCase):
    def test_a_rollback_recovered_while_the_registry_is_busy_stays_open_for_the_next_try(self):
        self.assertEqual(self.install_into(self.link).data["registry"], "updated")
        rollback = ("rollback", "--target", str(self.link), *AUTHOR)
        self.crash(*rollback, patch={MODULE + "_restore_registry": broken_after(MODULE + "_restore_registry", 0)})
        self.assertEqual(self.states(), ["installed"])
        registry_after_install = self.box.registry.read_bytes()

        with self.box.holding(self.registry_lock()):
            refused = self.box.run(*rollback)
        self.assertEqual((refused.code, self.states()), (3, ["installed"]))
        self.assertIn("登记文件", refused.err)

        # The registry still names the new baseline while the directory holds the old content: not closed as if done.
        self.assertEqual(self.box.registry.read_bytes(), registry_after_install)
        finished = self.box.run(*rollback)
        self.assertEqual((finished.code, finished.data["registry"]), (0, "restored"))
        self.assertEqual(self.box.registry.read_bytes(), self.registry_before)
        self.assertEqual(self.states(), ["rolled-back"])

    def test_a_record_closed_before_its_registry_was_restored_is_completed(self):
        """The order an earlier version of the tool wrote: state first, registry second."""
        self.assertEqual(self.install_into(self.link).data["registry"], "updated")
        record, = self.box.records()
        backup = self.box.state / "backups" / record["install_id"]
        shutil.rmtree(str(self.copy))
        shutil.copytree(str(backup / "before"), str(self.copy))
        record.update(state="rolled-back", registry={**record["registry"], "result": "updated"})
        (backup / "install.json").write_text(json.dumps(record), encoding="utf-8")

        result = self.rollback(self.link)
        self.assertEqual((result.code, result.data["registry"]), (0, "restored"))
        self.assertEqual(self.box.registry.read_bytes(), self.registry_before)
        self.assertEqual(self.box.status(), "")

    def test_a_directory_put_back_by_hand_closes_the_install_and_restores_the_registry(self):
        self.assertEqual(self.install_into(self.link).code, 0)
        record, = self.box.records()
        shutil.rmtree(str(self.copy))
        shutil.copytree(str(self.box.state / "backups" / record["install_id"] / "before"), str(self.copy))

        result = self.rollback(self.link, text=True)
        self.assertEqual(result.code, 0, result)
        self.assertIn("这次运行之前已经是安装前的内容，这次只补上了记录", result.out)
        self.assertIn("登记里的基线已恢复", result.out)
        self.assertNotIn("rolled_back", result.out)
        self.assertEqual((self.box.registry.read_bytes(), self.box.status()), (self.registry_before, ""))
        self.assertEqual(self.box.run(*self.rollback_args(self.link)).data["rolled_back_copy"], False)

    def rollback_args(self, target: Path) -> tuple:
        return ("rollback", "--target", str(target), *AUTHOR)

    def test_the_record_says_how_the_directory_was_swapped(self):
        self.assertEqual(self.install_into(self.entry).code, 0)
        self.assertEqual(self.box.records()[0]["swap_method"], "atomic")
        self.assertEqual(self.box.records()[0].get("swap"), None)

    def test_a_three_rename_swap_is_recorded_as_such(self):
        result = self.box.in_process("install", self.id, "--target", str(self.entry), *AUTHOR, "--confirm", self.id,
                                     patch={MODULE + "_atomic_exchange": lambda *args: False})
        self.assertEqual(result.code, 0, result)
        self.assertEqual((self.box.records()[0]["swap_method"], self.box.marks(self.entry)),
                         ("three-renames", self.box.marks(Path(self.view["root"]) / "files")))


class SnapshotTests(ReviewCase):
    """An HTTP upstream's baseline is a snapshot in the repository. It and the registry must change in one step."""

    def setUp(self):
        super().setUp()
        self.view = self.box.ready("feed")
        self.id = self.view["candidate_id"]
        self.copy = self.box.repo / FEED_DIR
        self.before = self.box.marks(self.copy)
        self.snapshot_dirs = lambda: sorted(path.name for path in (self.box.registry.parent / "baselines/feed").iterdir())
        self.original_snapshot = self.snapshot_dirs()

    def test_an_install_cut_between_its_snapshot_and_the_registry_does_not_lock_the_tool(self):
        install = ("install", self.id, "--target", str(self.copy), *AUTHOR, "--confirm", self.id)
        save = {"skill_update.registry.save": broken_after("skill_update.registry.save", 0)}
        self.crash(*install, patch=save)
        self.assertEqual(self.box.marks(self.copy), self.box.marks(Path(self.view["root"]) / "files"))
        self.assertEqual(self.box.run("check", "feed").code, 0)  # every command used to stop with exit code 2 here

        undone = self.rollback(self.copy)
        self.assertEqual((undone.code, undone.data["state"]), (0, "rolled-back"))
        self.assertEqual((self.box.marks(self.copy), self.box.registry.read_bytes()), (self.before, self.registry_before))
        self.assertEqual(self.snapshot_dirs(), self.original_snapshot)

    def test_a_rollback_cut_between_its_snapshot_and_the_registry_does_not_lock_the_tool(self):
        rollback = ("rollback", "--target", str(self.copy), *AUTHOR)
        self.assertEqual(self.install_into(self.copy).code, 0)
        save = {"skill_update.registry.save": broken_after("skill_update.registry.save", 0)}
        self.crash(*rollback, patch=save)
        self.assertEqual(self.box.run("check", "feed").code, 0)

        self.assertEqual(self.rollback(self.copy).code, 0)
        self.assertEqual((self.box.marks(self.copy), self.box.registry.read_bytes()), (self.before, self.registry_before))
        self.assertEqual(self.snapshot_dirs(), self.original_snapshot)

    def test_pin_finds_every_baseline_before_it_writes_any_snapshot(self):
        older = self.box.root / "older-skill.md"
        older.write_text(harness.FEED_BASE.replace("run curl", "run wget"), encoding="utf-8")
        result = self.box.run("pin", "feed", "demo", "--ref", "no-such-tag", "--snapshot", f"SKILL.md={older}")
        self.assertNotEqual(result.code, 0)
        self.assertEqual(self.box.run("check").code, 0)
        self.assertEqual((self.box.registry.read_bytes(), self.snapshot_dirs()), (self.registry_before, self.original_snapshot))


class ResolveTests(ReviewCase):
    def candidate_with_a_file_upstream_deleted(self) -> dict:
        old = self.copy / "references/old.md"
        old.write_text("old reference\nwith a note added locally\n", encoding="utf-8")
        self.box.commit("edit a reference upstream is about to remove")
        view = self.box.candidate()
        conflict, = [item for item in view["conflicts"] if item["kind"] == "deleted-upstream"]
        return view, conflict

    def test_taking_the_upstream_side_of_a_deleted_file_can_be_settled(self):
        view, conflict = self.candidate_with_a_file_upstream_deleted()
        root = Path(view["root"])
        settled = self.box.resolve(view["candidate_id"], "--side", f"{conflict['id']}=theirs", "--reason", "gone upstream")
        self.assertEqual(settled.code, 0, settled)
        self.assertFalse((root / "files/references/old.md").exists())
        self.assertTrue((root / "resolution.diff").is_file())
        self.assertIn("references/old.md", (root / "resolution.diff").read_text(encoding="utf-8"))
        # What is left to do names the lost lines of the removed file, and nothing claims the candidate was tampered with.
        steps = {item["step"]: item for item in settled.data["todo"]}
        self.assertIn("references/old.md", steps["accept-loss"]["files"])
        accepted = self.box.resolve(view["candidate_id"], "--accept-loss", "references/old.md", "--reason", "the file is gone")
        self.assertEqual(accepted.code, 0, accepted)
        self.assertEqual(accepted.data["adjustments"]["files"]["references/old.md"]["accepted"], True)
        self.assertEqual(self.box.resolve(view["candidate_id"]).code, 0)


class EntryTests(ReviewCase):
    def test_a_later_release_goes_into_an_entry_that_holds_an_earlier_install(self):
        self.assertEqual(self.install_into(self.entry).code, 0)
        second = self.next_release()
        result = self.install_into(self.entry, second["candidate_id"])
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.box.marks(self.entry), self.box.marks(Path(second["root"]) / "files"))
        undone = self.rollback(self.entry)
        self.assertEqual(undone.code, 0, undone)
        self.assertEqual(self.box.marks(self.entry), self.box.marks(Path(self.view["root"]) / "files"))

    def test_finder_files_stay_where_they_are_and_are_never_compared(self):
        junk = {self.entry / ".DS_Store": b"\x00\x00\x00\x01Bud1",
                self.entry / "references/.DS_Store": b"junk",
                self.copy / ".DS_Store": b"junk in the repository copy, untracked and not ignored"}
        for path, data in junk.items():
            path.write_bytes(data)
        checked = self.box.run("check", "demo")
        self.assertEqual(checked.code, 0, checked)
        self.assertNotIn(".DS_Store", checked.data["skills"][0]["local"]["undeclared"])

        self.assertEqual(self.install_into(self.entry).code, 0)
        self.assertEqual(self.install_into(self.link).code, 0)
        self.assertEqual({path: path.read_bytes() for path in junk}, junk)
        self.assertEqual(self.rollback(self.entry).code, 0)
        self.assertEqual(self.rollback(self.link).code, 0)
        self.assertEqual({path: path.read_bytes() for path in junk}, junk)

    def test_replaced_files_and_directories_keep_their_permission_bits(self):
        kept = {"SKILL.md": 0o600, "LICENSE": 0o664, "scripts": 0o700, "scripts/cli.mjs": 0o664}
        for path, bits in kept.items():
            (self.entry / path).chmod(bits)

        self.assertEqual(self.install_into(self.entry).code, 0)
        modes = {str(path.relative_to(self.entry)): os.stat(str(path)).st_mode & 0o777 for path in self.entry.rglob("*")}
        self.assertEqual({path: modes[path] for path in kept}, kept)
        self.assertEqual((modes["references/new.md"], modes["references"]), (0o644, 0o755))  # new: as the candidate has them

    def test_a_target_in_another_checkout_of_the_same_repository_is_refused(self):
        worktree, entries = self.box.root / "worktree", self.box.root / "entries"
        self.box.git("worktree", "add", "-q", "-b", "review", str(worktree))
        entries.mkdir()
        os.symlink(str(self.copy), str(entries / "demo"))

        def from_there(*args, json_output=True):
            return self.box.run("--repo", str(worktree), "--entry-root", str(entries), *args, json_output=json_output)

        checked = from_there("check", "demo")
        self.assertEqual(checked.code, 0, checked)
        self.assertTrue(any("另一个检出" in warning for warning in checked.data["skills"][0]["warnings"]), checked.data)

        view = from_there("candidate", "demo").data
        sides = [part for conflict in view["conflicts"] for part in ("--side", f"{conflict['id']}=theirs")]
        settled = from_there("resolve", view["candidate_id"], "--take-suggested", *sides, "--reason", "upstream rewrote it")
        fixed = self.box.root / "cli-fixed.mjs"
        fixed.write_text(harness.CLI_PLAIN, encoding="utf-8")
        checked = from_there("resolve", view["candidate_id"], "--replace", f"scripts/cli.mjs={fixed}", "--reason", "no generator meta")
        verified = from_there("verify", "demo", "--dir", f"{view['root']}/files")
        self.assertEqual((settled.code, checked.code, verified.code), (0, 0, 0), (settled.err, checked.err, verified.err))
        refused = from_there("install", view["candidate_id"], "--target", str(entries / "demo"), *AUTHOR,
                             "--confirm", view["candidate_id"])
        self.assertEqual(refused.code, 3, refused)
        self.assertIn("另一个检出", " ".join(refused.errors()))
        self.assertEqual(self.box.run("rollback", "--target", str(entries / "demo"), *AUTHOR).code, 3)
        self.assertEqual((self.box.marks(self.copy), self.box.registry.read_bytes(), self.box.records()),
                         (self.box.marks(self.copy), self.registry_before, []))


class DirectoryTests(ReviewCase):
    """Found by running the review's scripts again on the fixed tool: an install into a target that has a
    directory the candidate does not have failed, and an empty one used to go for good."""

    def directories(self, root: Path) -> dict:
        return {str(path.relative_to(root)): os.stat(str(path)).st_mode & 0o7777
                for path in root.rglob("*") if path.is_dir()}

    def release_with(self, **files) -> dict:
        self.box.release("v1.2.0", **{"SKILL.md": harness.SKILL_V11, **files})  # SKILL.md as in v1.1.0: nothing new to settle there
        return self.box.ready()

    def test_a_directory_whose_files_the_candidate_removes_goes_with_them_and_comes_back_as_it_was(self):
        self.assertEqual(self.install_into(self.entry).code, 0)
        second = self.release_with(**{"references/new.md": None})
        (self.entry / "references").chmod(0o700)

        self.assertEqual(self.install_into(self.entry, second["candidate_id"]).code, 0)
        self.assertFalse((self.entry / "references").exists())
        self.assertEqual(self.box.marks(self.entry), self.box.marks(Path(second["root"]) / "files"))

        self.assertEqual(self.rollback(self.entry).code, 0)  # undoes the second install only
        self.assertEqual((self.box.marks(self.entry), self.directories(self.entry)["references"]),
                         (self.box.marks(Path(self.view["root"]) / "files"), 0o700))

    def test_a_directory_that_holds_no_file_stays_through_an_install_and_its_rollback(self):
        for name in ("empty", "nested/inner/leaf", "references/notes"):
            (self.entry / name).mkdir(parents=True)
        (self.entry / "empty").chmod(0o700)
        before = self.directories(self.entry)

        self.assertEqual(self.install_into(self.entry).code, 0)
        self.assertEqual((self.box.marks(self.entry), self.directories(self.entry)),
                         (self.box.marks(Path(self.view["root"]) / "files"), before))
        self.assertEqual(self.rollback(self.entry).code, 0)
        self.assertEqual((self.box.marks(self.entry), self.directories(self.entry)), (self.before, before))

    def test_a_file_added_into_an_empty_directory_goes_on_rollback_and_the_directory_stays(self):
        (self.entry / "extras").mkdir()
        second = self.release_with(**{"extras/notes.md": "notes from upstream\n"})

        self.assertEqual(self.install_into(self.entry, second["candidate_id"]).code, 0)
        self.assertTrue((self.entry / "extras/notes.md").is_file())
        self.assertEqual(self.rollback(self.entry).code, 0)
        self.assertEqual((self.box.marks(self.entry), sorted(os.listdir(str(self.entry / "extras")))), (self.before, []))

    def test_an_empty_directory_of_the_repository_copy_is_left_alone(self):
        (self.copy / "scratch").mkdir()
        self.assertEqual(self.install_into(self.link).code, 0)
        self.assertEqual((self.link / "scratch").is_dir(), True)
        self.assertEqual(self.rollback(self.link).code, 0)
        self.assertEqual((self.link / "scratch").is_dir(), True)
        self.assertEqual(self.box.status(), "")  # git does not track an empty directory


class BusyAndLateChangeTests(ReviewCase):
    def test_a_busy_registry_stops_an_install_into_the_repository_copy_before_anything_changes(self):
        with self.box.holding(self.registry_lock()):
            refused = self.install_into(self.link)
        self.assertEqual(refused.code, 3, refused)
        self.assertIn("登记文件", refused.err)
        self.assertEqual((self.box.marks(self.copy), self.box.registry.read_bytes(), self.states(), self.box.status()),
                         (self.box.marks(self.copy), self.registry_before, [], ""))

    def test_a_busy_registry_stops_a_rollback_of_the_repository_copy_before_anything_changes(self):
        self.assertEqual(self.install_into(self.link).code, 0)
        installed, registry_installed = self.box.marks(self.copy), self.box.registry.read_bytes()
        with self.box.holding(self.registry_lock()):
            refused = self.rollback(self.link)
        self.assertEqual((refused.code, self.states()), (3, ["installed"]))
        self.assertEqual((self.box.marks(self.copy), self.box.registry.read_bytes()), (installed, registry_installed))

    def test_a_target_edited_while_a_rollback_is_prepared_is_left_alone(self):
        self.assertEqual(self.install_into(self.entry).code, 0)
        edit = "saved by an editor while the rollback ran\n"

        def save():
            (self.entry / "SKILL.md").write_text(edit, encoding="utf-8")

        refused = self.box.in_process("rollback", "--target", str(self.entry), *AUTHOR,
                                      patch={MODULE + "_undone": followed_by(MODULE + "_undone", save)})
        self.assertEqual(refused.code, 3, refused)
        self.assertEqual((self.entry / "SKILL.md").read_text(encoding="utf-8"), edit)
        self.assertEqual(self.states(), ["installed"])
        shutil.copy2(str(Path(self.view["root"]) / "files/SKILL.md"), str(self.entry / "SKILL.md"))
        self.assertEqual(self.rollback(self.entry).code, 0)
        self.assertEqual(self.box.marks(self.entry), self.before)

    def test_a_candidate_is_one_candidate_to_its_lock_however_its_path_is_spelled(self):
        root = Path(self.view["root"])
        odd = os.path.join(str(root), "..", root.name)
        with self.box.holding(self.box.lock_for("candidate", str(root))):
            refused = self.box.run("resolve", odd)
        self.assertEqual((refused.code, "另一个进程" in refused.err), (3, True))


class LeftoverTests(ReviewCase):
    def test_a_plain_rollback_undoes_the_install_in_place_however_many_attempts_came_after_it(self):
        self.assertEqual(self.install_into(self.entry).code, 0)
        second = self.next_release()
        staged = ("install", second["candidate_id"], "--target", str(self.entry), *AUTHOR, "--confirm", second["candidate_id"])
        self.crash(*staged, patch={MODULE + "_stage": broken_after(MODULE + "_stage", 0)})

        undone = self.rollback(self.entry)
        self.assertEqual((undone.code, undone.data["state"]), (0, "rolled-back"), undone)
        self.assertEqual((self.box.marks(self.entry), self.states()), (self.before, ["rolled-back", "abandoned"]))
        again = self.rollback(self.entry)  # nothing is in place any more: still a successful no-op
        self.assertEqual(again.code, 0, again)

    def test_rollback_says_so_when_every_attempt_stopped_before_the_swap(self):
        second = self.next_release()
        staged = ("install", second["candidate_id"], "--target", str(self.entry), *AUTHOR, "--confirm", second["candidate_id"])
        self.crash(*staged, patch={MODULE + "_stage": broken_after(MODULE + "_stage", 0)})

        refused = self.rollback(self.entry)
        self.assertEqual((refused.code, self.states()), (3, ["abandoned"]), refused)
        self.assertIn("没有停在目录里的安装", " ".join(refused.errors()))
        self.assertEqual(self.box.marks(self.entry), self.before)

    def test_check_reports_a_staging_directory_a_killed_install_left_and_removes_nothing(self):
        leftover = self.entry.parent / ".skill-update-demo.deadbeef.new"
        (leftover / "references").mkdir(parents=True)
        (leftover / "SKILL.md").write_text("a copy of the skill\n", encoding="utf-8")

        checked, shown = self.box.run("check", "demo"), self.box.run("check", "demo", json_output=False)
        self.assertEqual((checked.code, shown.code), (0, 0))
        self.assertTrue(any(str(leftover) in warning for warning in checked.data["skills"][0]["warnings"]), checked.data)
        self.assertIn(str(leftover), shown.out)
        self.assertTrue(leftover.is_dir())

        self.assertEqual(self.install_into(self.entry).code, 0)
        self.assertEqual(self.box.leftovers(self.entry), [])
