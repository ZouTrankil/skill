"""resolve and verify: settling conflicts, replacing a file by hand, confirming a lost line, checking the page."""

import json
import os
import unittest
from unittest import mock
from pathlib import Path

from . import harness
from .harness import CLI_PLAIN, CLI_WITH_COLOPHON, SKILL_V11


class ResolveTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)
        self.view = self.box.candidate()
        self.root = Path(self.view["root"])
        self.id = self.view["candidate_id"]

    def sides(self, view) -> dict:
        return {item["id"]: item["resolved"] and item["resolved"]["side"] for item in view["conflicts"]}

    def test_partial_resolution_leaves_the_rest_open(self):
        result = self.box.resolve(self.id, "--side", "c1=theirs", "--reason", "upstream has that line elsewhere")
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.sides(result.data), {"c1": "theirs", "c2": None, "c3": None})
        self.assertEqual(result.data["status"], "conflicted")
        self.assertEqual(result.data["todo"], [{"step": "resolve", "conflicts": ["c2", "c3"]}, {"step": "verify"}])

    def test_suggested_choices_settle_every_conflict_and_leave_a_record(self):
        result = self.box.resolve(self.id, "--take-suggested")
        self.assertEqual(result.code, 0, result)
        self.assertEqual(result.data["status"], "resolved")
        self.assertEqual(self.sides(result.data), {"c1": "theirs", "c2": "theirs", "c3": "theirs"})
        files = self.box.files(self.root / "files")
        self.assertEqual(files["scripts/moved.txt"], harness.MOVED_UPSTREAM.encode())
        text = files["SKILL.md"].decode("utf-8")
        self.assertEqual(text, SKILL_V11.replace("# Demo\n\n", "# Demo\n\nLocal rule: answer in Chinese.\n\n"))
        self.assertNotIn("<<<<<<<", text)
        self.assertTrue((self.root / "conflicted/SKILL.md").is_file())
        self.assertTrue((self.root / "resolution.diff").is_file())
        self.assertEqual([(item["id"], item["kind"], item["side"]) for item in result.data["resolutions"]],
                         [("c1", "content", "theirs"), ("c2", "content", "theirs"), ("c3", "content", "theirs")])
        self.assertEqual([item["status"] for item in result.data["adjustments"]["declared"]], ["kept", "absorbed"])
        self.assertEqual({path: info["status"] for path, info in result.data["adjustments"]["files"].items()},
                         {"SKILL.md": "kept", "scripts/moved.txt": "kept"})

    def test_an_adjustment_that_only_deletes_stays_a_local_adjustment(self):
        """Upstream cannot take over a deletion the release has not made itself: while the line stays deleted,
        the adjustment is the repository's own. One the release made too is absorbed."""
        (self.box.repo / harness.DEMO_DIR / "LICENSE").write_text(harness.LICENSE.replace("Copyright (c) 2026 test\n\n", ""),
                                                                   encoding="utf-8")
        self.box.declare("demo", {"files": ["LICENSE"], "summary": "no copyright line"})
        # 同秒创建的候选不能靠随机后缀排序来选取。
        with mock.patch.object(self.box, "latest_candidate", side_effect=AssertionError("不能按名称猜候选")):
            view = self.box.ready()
        declared = {tuple(item["files"]): item["status"] for item in view["adjustments"]["declared"]}
        self.assertEqual(declared, {("SKILL.md",): "kept", ("scripts/moved.txt",): "absorbed", ("LICENSE",): "kept"})
        removed = view["adjustments"]["files"]["LICENSE"]
        self.assertEqual((removed["total"], removed["in_upstream"], removed["deleted"], removed["deleted_in_upstream"], removed["back"]),
                         (0, 0, 1, 1, 0))
        moved = view["adjustments"]["files"]["scripts/moved.txt"]
        self.assertEqual((moved["total"], moved["in_upstream"], moved["deleted"], moved["deleted_in_upstream"]), (4, 4, 2, 0))
        report = (Path(view["root"]).expanduser() / "report.md").read_text(encoding="utf-8")
        self.assertIn("本地删除 1 行，上游发布里还有 1 行", report)
        self.assertIn("仍是本地调整", report)

    def test_two_positions_of_one_text_must_take_the_same_side(self):
        before = self.box.marks(self.root / "files")
        result = self.box.resolve(self.id, "--side", "c2=theirs", "--side", "c3=ours")
        self.assertEqual(result.code, 3)
        self.assertIn("同一段文本", result.errors()[0])
        self.assertEqual(self.box.marks(self.root / "files"), before)
        self.assertEqual(self.box.resolve(self.id).data["status"], "conflicted")

    def test_choosing_one_position_takes_the_other_along(self):
        result = self.box.resolve(self.id, "--side", "c2=ours")
        sides = self.sides(result.data)
        self.assertEqual((sides["c2"], sides["c3"]), ("ours", "ours"))
        reason = next(item["resolved"]["reason"] for item in result.data["conflicts"] if item["id"] == "c3")
        self.assertIn("随之选择", reason)
        self.assertEqual(self.box.files(self.root / "files")["scripts/moved.txt"], harness.MOVED_LOCAL.encode())

    def test_taking_the_local_side_where_upstream_moved_the_text_is_flagged(self):
        result = self.box.resolve(self.id, "--side", "c1=ours")
        info = result.data["adjustments"]["files"]["SKILL.md"]
        self.assertEqual((info["status"], info["duplicated"]), ("kept", 1))
        self.assertIn("出现了两次", (self.root / "report.md").read_text(encoding="utf-8"))

    def test_unknown_conflict_or_side_value_is_refused(self):
        for flag, word in (("c9=theirs", "c9"), ("c1=both", "both"), ("c1=base", "base")):
            result = self.box.resolve(self.id, "--side", flag)
            self.assertEqual(result.code, 3, flag)
            self.assertIn(word, result.errors()[0])
        self.assertFalse((self.root / "resolution.diff").exists())
        self.assertEqual(self.box.resolve(self.id).data["status"], "conflicted")

    def test_a_file_can_be_replaced_by_hand(self):
        fixed = self.box.root / "cli-fixed.mjs"
        fixed.write_text(CLI_PLAIN, encoding="utf-8")
        no_reason = self.box.resolve(self.id, "--replace", f"scripts/cli.mjs={fixed}")
        self.assertEqual(no_reason.code, 3)
        self.assertIn("--reason", no_reason.errors()[0])
        unknown = self.box.resolve(self.id, "--replace", f"references/missing.md={fixed}", "--reason", "x")
        self.assertEqual(unknown.code, 3)
        self.assertIn("候选里已有的文件", unknown.errors()[0])
        result = self.box.resolve(self.id, "--replace", f"scripts/cli.mjs={fixed}", "--reason", "no generator meta")
        self.assertEqual(result.code, 0, result)
        self.assertEqual(result.data["files"]["scripts/cli.mjs"], "manual")
        self.assertEqual(self.box.files(self.root / "files")["scripts/cli.mjs"], CLI_PLAIN.encode())
        self.assertEqual([(item["id"], item["kind"], item["file"], item["reason"]) for item in result.data["resolutions"]],
                         [(None, "manual-edit", "scripts/cli.mjs", "no generator meta")])
        self.assertEqual(self.sides(result.data), {"c1": None, "c2": None, "c3": None})

    def test_local_lines_that_did_not_survive_block_the_install_until_confirmed(self):
        upstream = self.box.root / "upstream-skill.md"
        upstream.write_text(SKILL_V11, encoding="utf-8")
        result = self.box.resolve(self.id, "--take-suggested", "--replace", f"SKILL.md={upstream}", "--reason", "by hand")
        self.assertEqual(result.code, 0, result)
        info = result.data["adjustments"]["files"]["SKILL.md"]
        self.assertEqual((info["status"], info["missing"], info["back"], info["accepted"]), ("dropped", 1, 0, False))
        self.assertIn({"step": "accept-loss", "files": ["SKILL.md"]}, result.data["todo"])
        self.assertIn("有丢失", (self.root / "report.md").read_text(encoding="utf-8"))
        kept_file = self.box.resolve(self.id, "--accept-loss", "LICENSE", "--reason", "not mine to give up")
        self.assertEqual(kept_file.code, 3)
        self.assertIn("只能用于", kept_file.errors()[0])
        self.assertEqual(self.box.resolve(self.id, "--accept-loss", "SKILL.md").code, 3)
        accepted = self.box.resolve(self.id, "--accept-loss", "SKILL.md", "--reason", "the rule lives in the repo README now")
        self.assertEqual(accepted.code, 0, accepted)
        self.assertTrue(accepted.data["adjustments"]["files"]["SKILL.md"]["accepted"])
        self.assertEqual([step["step"] for step in accepted.data["todo"]], ["verify"])
        record = [item for item in accepted.data["resolutions"] if item["kind"] == "lost-adjustment"]
        self.assertEqual([(item["file"], item["accepted"], item["reason"]) for item in record],
                         [("SKILL.md", "dropped", "the rule lives in the repo README now")])

    def test_a_line_the_copy_had_deleted_coming_back_is_a_loss_too(self):
        kept = SKILL_V11.replace("# Demo\n\n", "# Demo\n\nLocal rule: answer in Chinese.\n\n")
        kept = kept.replace("## Notes\n", "step two\n\n## Notes\n")
        by_hand = self.box.root / "by-hand.md"
        by_hand.write_text(kept, encoding="utf-8")
        result = self.box.resolve(self.id, "--take-suggested", "--replace", f"SKILL.md={by_hand}", "--reason", "by hand")
        info = result.data["adjustments"]["files"]["SKILL.md"]
        self.assertEqual((info["status"], info["missing"], info["back"]), ("restored", 0, 1))
        self.assertIn({"step": "accept-loss", "files": ["SKILL.md"]}, result.data["todo"])


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)

    def _settled(self) -> dict:
        view = self.box.candidate()
        self.box.resolve(view["candidate_id"], "--take-suggested")
        return self.box.resolve(view["candidate_id"]).data

    def _verify(self, view):
        return self.box.run("verify", "demo", "--dir", str(Path(view["root"]) / "files"))

    def test_page_with_a_generator_tag_fails_and_the_failure_is_recorded(self):
        view = self._settled()
        result = self._verify(view)
        self.assertEqual(result.code, 1)
        self.assertFalse(result.data["ok"])
        self.assertEqual([item["check"] for item in result.data["findings"]], ["generator-meta"])
        self.assertGreater(result.data["page_bytes"], 0)
        again = self.box.resolve(view["candidate_id"]).data
        self.assertEqual((again["verify"]["required"], again["verify"]["ok"]), (True, False))
        self.assertIn({"step": "verify"}, again["todo"])
        refused = self.box.run("install", view["candidate_id"], "--target", str(self.box.home / ".codex/skills/demo"),
                               "--authorized-by", "tester", "--confirm", view["candidate_id"])
        self.assertEqual(refused.code, 3)
        self.assertIn("没有通过", refused.errors()[0])

    def test_page_with_a_byline_fails_on_both_checks(self):
        view = self._settled()
        cli = self.box.root / "cli-colophon.mjs"
        cli.write_text(CLI_WITH_COLOPHON, encoding="utf-8")
        self.box.resolve(view["candidate_id"], "--replace", f"scripts/cli.mjs={cli}", "--reason", "try")
        findings = [item["check"] for item in self._verify(view).data["findings"]]
        self.assertEqual(findings, ["colophon-element", "colophon-text"])

    def test_clean_page_passes_and_opens_the_install(self):
        view = self.box.ready()
        self.assertEqual((view["verify"]["required"], view["verify"]["ok"], view["verify"]["current"]), (True, True, True))
        self.assertEqual(view["todo"], [])

    def test_editing_a_verified_candidate_makes_the_verification_stale(self):
        view = self.box.ready()
        other = self.box.root / "other-license.txt"
        other.write_text("Different terms\n", encoding="utf-8")
        result = self.box.resolve(view["candidate_id"], "--replace", f"LICENSE={other}", "--reason", "try")
        self.assertFalse(result.data["verify"]["current"])
        self.assertIn({"step": "verify"}, result.data["todo"])
        refused = self.box.run("install", view["candidate_id"], "--target", str(self.box.home / ".codex/skills/demo"),
                               "--authorized-by", "tester", "--confirm", view["candidate_id"])
        self.assertEqual(refused.code, 3)
        self.assertIn("又改动过", refused.errors()[0])

    def test_repo_copy_can_be_verified_directly(self):
        before = sorted(os.listdir(self.box.home))
        result = self.box.run("verify", "demo")
        self.assertEqual(result.code, 0, result)
        self.assertTrue(result.data["ok"])
        self.assertEqual(result.data["findings"], [])
        self.assertEqual(sorted(os.listdir(self.box.home)), before)
        self.assertEqual(self.box.status(), "")

    def test_skill_without_a_registered_check(self):
        result = self.box.run("verify", "feed")
        self.assertEqual(result.code, 2)
        self.assertIn("没有登记校验方法", result.errors()[0])
