"""candidate: the proposal that waits outside the repository, with its reports."""

import json
import unittest
from pathlib import Path

from . import harness
from .harness import CLI_WITH_META, ENTRY_FILES, FEED_BASE, FEED_NEW, LICENSE

CONSTRAINT = "本仓库仅在用户显式调用 `$feed` 时使用本技能。\n"


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)

    def _files(self, view) -> dict:
        return self.box.files(Path(view["root"]) / "files")

    def test_clean_merge_keeps_every_local_adjustment(self):
        view = self.box.candidate("feed")
        self.assertEqual(view["status"], "clean")
        self.assertEqual(view["conflicts"], [])
        self.assertEqual(view["todo"], [])
        files = self._files(view)
        self.assertEqual(files["SKILL.md"], FEED_NEW.replace("# Feed\n\n", "# Feed\n\n" + CONSTRAINT + "\n").encode())
        local = self.box.files(self.box.repo / harness.FEED_DIR)
        for path in ("LICENSE", "agents/openai.yaml", ".gitignore"):
            self.assertEqual(files[path], local[path], path)
        self.assertEqual({path: info["status"] for path, info in view["adjustments"]["files"].items()},
                         {".gitignore": "kept", "LICENSE": "kept", "SKILL.md": "kept", "agents/openai.yaml": "kept"})
        self.assertEqual([item["status"] for item in view["adjustments"]["declared"]], ["kept"] * 3)
        self.assertEqual(view["upstream"]["is_latest_release"], True)

    def test_differences_are_written_next_to_the_candidate(self):
        view = self.box.candidate("feed")
        root = Path(view["root"])
        for name in ("report.md", "changes.diff", "adjustments.diff", "manifest.json", "files/SKILL.md",
                     "sources/ours/SKILL.md", "sources/theirs/SKILL.md"):
            self.assertTrue((root / name).is_file(), name)
        self.assertIn("+2. run curl with --compressed to request it", (root / "changes.diff").read_text(encoding="utf-8"))
        self.assertIn("+" + CONSTRAINT.rstrip("\n"), (root / "adjustments.diff").read_text(encoding="utf-8"))
        for name in ("changes.diff", "adjustments.diff"):
            headers = [line for line in (root / name).read_text(encoding="utf-8").splitlines() if line[:4] in ("--- ", "+++ ")]
            self.assertTrue(headers, name)
            for line in headers:  # a path inside the compared pair, never this machine's temporary directory
                self.assertRegex(line, r"^(--- a/old/|\+\+\+ b/new/|(---|\+\+\+) /dev/null)", (name, line))
        self.assertIn("skill-update", (root / "report.md").read_text(encoding="utf-8"))
        self.assertEqual(json.loads((root / "manifest.json").read_text(encoding="utf-8"))["candidate_id"],
                         view["candidate_id"])

    def test_conflicts_carry_a_suggestion_and_moved_text_is_linked(self):
        view = self.box.candidate("demo")
        self.assertEqual(view["status"], "conflicted")
        by_id = {item["id"]: item for item in view["conflicts"]}
        self.assertEqual(sorted(by_id), ["c1", "c2", "c3"])
        self.assertEqual(by_id["c1"]["file"], "SKILL.md")
        self.assertEqual(by_id["c1"]["suggestion"]["side"], "theirs")
        self.assertEqual(by_id["c1"]["suggestion"]["because"], "absorbed")
        for one, other in (("c2", "c3"), ("c3", "c2")):
            self.assertEqual(by_id[one]["file"], "scripts/moved.txt")
            self.assertEqual(by_id[one]["suggestion"]["side"], "theirs")
            self.assertEqual(by_id[one]["suggestion"]["because"], "moved")
            self.assertEqual(by_id[one]["suggestion"]["with"], other)
        self.assertEqual([item["resolved"] for item in view["conflicts"]], [None, None, None])
        self.assertEqual([step["step"] for step in view["todo"]], ["resolve", "verify"])

    def test_both_sides_are_in_the_candidate_and_in_the_review_files(self):
        view = self.box.candidate("demo")
        root = Path(view["root"])
        text = self._files(view)["SKILL.md"].decode("utf-8")
        self.assertEqual(text.count("<<<<<<<"), 1)
        for side in ("step two (local tweak)", "step two (rewritten upstream)"):
            self.assertIn(side, text)
        for name in ("c1-SKILL.md.txt", "c2-scripts__moved.txt.txt", "c3-scripts__moved.txt.txt"):
            self.assertTrue((root / "conflicts" / name).is_file(), name)

    def test_based_on_the_latest_release_not_on_unreleased_commits(self):
        view = self.box.candidate("demo")
        self.assertEqual((view["upstream"]["ref"], view["upstream"]["is_latest_release"]), ("v1.1.0", True))
        self.assertNotIn("(unreleased)", self._files(view)["SKILL.md"].decode("utf-8"))
        head = self.box.candidate("demo", "--ref", "main")
        self.assertEqual((head["upstream"]["ref"], head["upstream"]["is_latest_release"]), ("main", False))
        self.assertIn("(unreleased)", self._files(head)["SKILL.md"].decode("utf-8"))

    def test_upstream_additions_removals_and_the_owner_s_own_files(self):
        view = self.box.candidate("demo")
        files = view["files"]
        self.assertEqual(files["references/new.md"], "added-upstream")
        self.assertEqual(files["references/old.md"], "removed-upstream")
        self.assertEqual(files["LICENSE"], "unchanged")
        self.assertNotIn(".demo-state.json", files)
        self.assertNotIn(".demo-state.json", self._files(view))
        self.assertTrue((self.box.repo / harness.DEMO_DIR / ".demo-state.json").is_file())

    def test_newer_release_wins_over_older_tags(self):
        self.box.release("v1.0.1", **{"references/patch.md": "patch release\n"})
        view = self.box.candidate("demo")
        self.assertEqual(view["upstream"]["ref"], "v1.1.0")

    def test_file_mode_changed_only_locally_is_kept_and_reported(self):
        view = self.box.candidate("demo")
        cli = self.box.tree(Path(view["root"]) / "files")["scripts/cli.mjs"]
        self.assertEqual(cli.mode, 0o100644)
        self.assertEqual(cli.data, CLI_WITH_META.encode("utf-8"))
        record = json.loads((Path(view["root"]) / "manifest.json").read_text(encoding="utf-8"))["files"]["scripts/cli.mjs"]
        self.assertIn("100644", record["mode_note"])

    def test_adjacent_change_in_an_http_upstream_is_a_conflict_that_keeps_the_local_line(self):
        self.box.feed.bodies["/SKILL.md"] = FEED_BASE.replace("intro text", "intro text (reworded upstream)").encode()
        view = self.box.candidate("feed")
        self.assertEqual(view["status"], "conflicted")
        self.assertEqual([(item["id"], item["file"]) for item in view["conflicts"]], [("c1", "SKILL.md")])
        self.assertIsNone(view["conflicts"][0]["suggestion"])
        self.assertIn(CONSTRAINT, self._files(view)["SKILL.md"].decode("utf-8"))
        self.assertEqual(view["adjustments"]["files"]["SKILL.md"]["status"], "pending")

    def test_stays_outside_the_repository_and_leaves_every_copy_alone(self):
        box = self.box
        registry, status = box.registry.read_bytes(), box.status()
        repo_copy, entry = box.marks(box.repo / harness.DEMO_DIR), box.marks(box.home / ".codex/skills/demo")
        view = box.candidate("demo")
        root = Path(view["root"]).resolve()
        self.assertEqual(root.parent, (box.state / "staging/demo").resolve())
        self.assertEqual(root.name, view["candidate_id"])
        self.assertEqual(box.status(), status)
        self.assertEqual(box.registry.read_bytes(), registry)
        self.assertEqual(box.marks(box.repo / harness.DEMO_DIR), repo_copy)
        self.assertEqual(box.marks(box.home / ".codex/skills/demo"), entry)
        self.assertFalse((box.state / "backups").exists())

    def test_same_upstream_twice_gives_two_candidates(self):
        first, second = self.box.candidate("demo"), self.box.candidate("demo")
        self.assertNotEqual(first["candidate_id"], second["candidate_id"])
        self.assertEqual(len(list((self.box.state / "staging/demo").iterdir())), 2)

    def test_local_skill_has_no_upstream(self):
        result = self.box.run("candidate", "homemade")
        self.assertEqual(result.code, 2)
        self.assertIn("没有上游", result.errors()[0])

    def test_http_upstream_has_no_history_to_pick_a_version_from(self):
        result = self.box.run("candidate", "feed", "--ref", "anything")
        self.assertEqual(result.code, 2)
        self.assertIn("没有历史", result.errors()[0])

    def test_reference_the_upstream_does_not_have_leaves_nothing_behind(self):
        result = self.box.run("candidate", "demo", "--ref", "v9.9.9")
        self.assertNotEqual(result.code, 0)
        self.assertFalse((self.box.state / "staging").exists())


class TamperedCandidateTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)
        self.view = self.box.ready()
        self.root = Path(self.view["root"])
        self.id = self.view["candidate_id"]

    def _refused(self, result, *words):
        self.assertEqual(result.code, 3, result)
        self.assertIn("在生成后被改动", result.errors()[0])
        for word in words:
            self.assertIn(word, result.errors()[0])

    def test_changed_file_blocks_resolve_verify_and_install(self):
        (self.root / "files/SKILL.md").write_text("edited by hand\n", encoding="utf-8")
        self._refused(self.box.resolve(self.id, "--side", "c1=theirs"), "SKILL.md")
        self._refused(self.box.run("verify", "demo", "--dir", str(self.root / "files")))
        target = self.box.home / ".codex/skills/demo"
        self._refused(self.box.run("install", self.id, "--target", str(target), "--authorized-by", "tester",
                                   "--confirm", self.id))

    def test_added_file_blocks_install(self):
        (self.root / "files/extra.md").write_text("smuggled in\n", encoding="utf-8")
        target = self.box.home / ".codex/skills/demo"
        result = self.box.run("install", self.id, "--target", str(target), "--authorized-by", "tester", "--confirm", self.id)
        self._refused(result, "多出的文件 extra.md")
        self.assertEqual(sorted(self.box.marks(target)), harness.ENTRY_FILES)


class LicenseTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)

    def test_license_removed_upstream_is_reported_and_blocks_install(self):
        self.box.release("v1.2.0", LICENSE=None)
        view = self.box.ready()
        self.assertEqual(view["license"]["status"], "missing")
        self.assertIn("许可证", (Path(view["root"]) / "report.md").read_text(encoding="utf-8"))
        target = self.box.home / ".codex/skills/demo"
        result = self.box.run("install", view["candidate_id"], "--target", str(target), "--authorized-by", "tester",
                              "--confirm", view["candidate_id"])
        self.assertEqual(result.code, 3)
        self.assertIn("许可证", result.errors()[0])

    def test_license_changed_upstream_needs_an_explicit_acceptance(self):
        self.box.release("v1.2.0", LICENSE=LICENSE + "Updated terms.\n")
        view = self.box.ready()
        self.assertEqual(view["license"]["status"], "changed-upstream")
        # The release also carries the unreleased commit, which drops a local line. Confirm that loss, so the license is the one thing left open.
        settled = self.box.resolve(view["candidate_id"], "--accept-loss", "SKILL.md", "--reason", "upstream rewrote the rule")
        self.assertEqual((settled.code, settled.data["todo"]), (0, []))
        target = self.box.home / ".codex/skills/demo"
        refused = self.box.run("install", view["candidate_id"], "--target", str(target), "--authorized-by", "tester",
                               "--confirm", view["candidate_id"])
        self.assertEqual(refused.code, 3)
        self.assertIn("--accept-license-change", refused.errors()[0])
        self.assertEqual(sorted(self.box.marks(target)), harness.ENTRY_FILES)
        accepted = self.box.run("install", view["candidate_id"], "--target", str(target), "--authorized-by", "tester",
                                "--confirm", view["candidate_id"], "--accept-license-change")
        self.assertEqual(accepted.code, 0, accepted)
        self.assertEqual((target / "LICENSE").read_text(encoding="utf-8"), LICENSE + "Updated terms.\n")

