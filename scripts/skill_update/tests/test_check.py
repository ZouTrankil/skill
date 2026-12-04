"""check: upstream, repo copy and machine entries. It changes nothing."""

import json
import unittest
from pathlib import Path

from . import harness
from .harness import FEED_BASE, FEED_LOCAL


def skill(result, name):
    return next(item for item in result.data["skills"] if item["name"] == name)


class CheckTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)

    def test_update_available_for_both_kinds_of_upstream(self):
        result = self.box.run("check")
        self.assertEqual(result.code, 0, result)
        self.assertEqual(skill(result, "demo")["status"], "update_available")
        self.assertEqual(skill(result, "feed")["status"], "update_available")
        self.assertEqual(result.data["summary"]["update_available"], ["demo", "feed"])
        self.assertEqual(result.data["errors"], [])

    def test_content_not_version_decides(self):
        result = self.box.run("check")
        feed = skill(result, "feed")
        self.assertEqual(feed["version"], {"baseline": "2.0.0", "latest": "2.0.0"})
        self.assertIn("content_changed_without_version_bump", feed["reasons"])

    def test_latest_release_and_unreleased_commits(self):
        upstream = skill(self.box.run("check"), "demo")["upstream"]
        self.assertEqual(upstream["baseline"]["ref"], "v1.0.0")
        self.assertEqual(upstream["latest_release"]["ref"], "v1.1.0")
        self.assertEqual(upstream["head"]["ref"], "main")
        self.assertEqual(upstream["unreleased"]["commits"], 1)
        self.assertEqual([item["path"] for item in upstream["unreleased"]["files"]], ["SKILL.md"])

    def test_up_to_date_when_upstream_still_matches_the_baseline(self):
        self.box.feed.bodies["/SKILL.md"] = FEED_BASE.encode()
        feed = skill(self.box.run("check", "feed"), "feed")
        self.assertEqual(feed["status"], "up_to_date")
        self.assertEqual(feed["reasons"], [])

    def test_repo_copy_compared_with_each_machine_entry(self):
        demo = skill(self.box.run("check"), "demo")
        entries = {item["kind"]: item for item in demo["entries"]}
        self.assertEqual(entries["link"]["relation"], "same")
        self.assertEqual(entries["copy"]["relation"], "same")
        (self.box.home / ".codex/skills/demo/SKILL.md").write_text(FEED_LOCAL, encoding="utf-8")
        (self.box.home / ".codex/skills/demo/extra.md").write_text("owner's note\n", encoding="utf-8")
        demo = skill(self.box.run("check", "demo"), "demo")
        copy = next(item for item in demo["entries"] if item["kind"] == "copy")
        self.assertEqual(copy["relation"], "differs")
        self.assertEqual(copy["differences"], {"modified": ["SKILL.md"], "missing_in_entry": [], "extra_in_entry": ["extra.md"]})
        self.assertEqual(skill(self.box.run("check", "demo"), "demo")["status"], "update_available")

    def test_repo_maintained_skill_gets_entries_only(self):
        result = self.box.run("check")
        home = skill(result, "homemade")
        self.assertEqual(home["status"], "ok")
        self.assertNotIn("upstream", home)
        self.assertNotIn("baseline_to_release", home)
        self.assertEqual(result.data["summary"]["local"], 1)

    def test_undeclared_and_stale_adjustments_are_listed(self):
        registry = json.loads(self.box.registry.read_text(encoding="utf-8"))
        registry["skills"][0]["local_adjustments"].append({"files": ["LICENSE"], "summary": "added long ago"})
        self.box.registry.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
        local = skill(self.box.run("check", "demo"), "demo")["local"]
        self.assertEqual(local["undeclared"], ["scripts/cli.mjs"])
        self.assertEqual(local["stale_declarations"], ["LICENSE"])
        self.assertIn("undeclared_local_changes", skill(self.box.run("check", "demo"), "demo")["reasons"])

    def test_license_that_upstream_also_has_needs_no_declaration(self):
        feed = skill(self.box.run("check", "feed"), "feed")
        self.assertEqual(feed["local"]["undeclared"], [])
        self.assertEqual(feed["local"]["stale_declarations"], [])
        self.assertEqual(feed["license"]["status"], "unchanged")

    def test_changes_nothing(self):
        box = self.box
        watched = [box.repo / harness.DEMO_DIR, box.repo / harness.FEED_DIR, box.home / ".codex/skills/demo", box.registry]
        before = [box.marks(path) if path.is_dir() else path.read_bytes() for path in watched]
        result = box.run("check")
        self.assertEqual(result.code, 0, result)
        after = [box.marks(path) if path.is_dir() else path.read_bytes() for path in watched]
        self.assertEqual(after, before)
        self.assertEqual(box.status(), "")
        self.assertFalse((box.state / "staging").exists())
        self.assertFalse((box.state / "backups").exists())

    def test_json_on_stdout_and_nothing_on_stderr(self):
        result = self.box.run("check")
        self.assertEqual(json.loads(result.out)["command"], "check")
        self.assertEqual(result.err, "")
        self.assertEqual(json.loads(result.out)["success"], True)

    def test_text_report_names_every_skill(self):
        text = self.box.run("check", json_output=False)
        self.assertEqual(text.code, 0)
        self.assertFalse(text.out.lstrip().startswith("{"))
        for name in ("demo", "feed", "homemade", "有更新"):
            self.assertIn(name, text.out)

    def test_offline_after_one_online_run(self):
        self.assertEqual(self.box.run("check").code, 0)
        result = self.box.run("check", "--offline")
        self.assertEqual(result.code, 0, result)
        self.assertTrue(result.data["offline"])
        self.assertEqual(result.data["summary"]["update_available"], ["demo", "feed"])

    def test_offline_without_cache_reports_an_error_per_skill(self):
        result = self.box.run("check", "--offline")
        self.assertEqual(result.code, 1)
        feed = skill(result, "feed")
        self.assertEqual(feed["status"], "error")
        self.assertIn("没有缓存", feed["error"])
        self.assertEqual(skill(result, "homemade")["status"], "ok")

    def test_unreachable_upstream_falls_back_to_the_cache_and_says_so(self):
        box = self.box
        self.assertEqual(box.run("check", "feed").code, 0)
        box.feed.stop()
        result = box.run("check", "feed")
        self.assertEqual(result.code, 0, result)
        feed = skill(result, "feed")
        self.assertTrue(feed["upstream"]["stale"])
        self.assertEqual(feed["status"], "update_available")
        self.assertTrue(any("缓存" in warning for warning in feed["warnings"]), feed["warnings"])
        self.assertIn("缓存", self.box.run("check", "feed", json_output=False).out)

    def test_selected_skills_only(self):
        result = self.box.run("check", "feed")
        self.assertEqual([item["name"] for item in result.data["skills"]], ["feed"])

    def test_unknown_skill_is_a_usage_error(self):
        result = self.box.run("check", "nosuch")
        self.assertEqual(result.code, 2)
        self.assertIn("登记里没有技能 nosuch", result.errors())

    def test_registry_with_a_machine_path_is_a_usage_error(self):
        registry = json.loads(self.box.registry.read_text(encoding="utf-8"))
        registry["skills"][1]["license"] = str(self.box.home / "LICENSE")
        self.box.registry.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
        result = self.box.run("check")
        self.assertEqual(result.code, 2)
        self.assertIn("必须是相对路径", result.errors()[0])
        self.assertFalse((self.box.state / "staging").exists())

    def test_registry_without_baseline_says_to_pin(self):
        registry = json.loads(self.box.registry.read_text(encoding="utf-8"))
        del registry["skills"][1]["baseline"]
        self.box.registry.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
        result = self.box.run("check")
        self.assertEqual(result.code, 2)
        self.assertIn("pin", result.errors()[0])


class PinTests(unittest.TestCase):
    def setUp(self):
        self.box = harness.Sandbox()
        self.addCleanup(self.box.close)

    def test_pinning_the_same_content_again_changes_nothing(self):
        registry = self.box.registry.read_text(encoding="utf-8")
        result = self.box.run("pin", "demo", "--ref", "v1.0.0")
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self.box.registry.read_text(encoding="utf-8"), registry)

    def test_pin_moves_the_baseline_to_the_content_the_copy_came_from(self):
        result = self.box.run("pin", "demo", "--ref", "v1.1.0")
        self.assertEqual(result.code, 0, result)
        self.assertEqual(self._baseline("demo")["ref"], "v1.1.0")
        demo = skill(self.box.run("check", "demo"), "demo")
        self.assertEqual(demo["status"], "up_to_date")
        self.assertEqual([item["path"] for item in demo["local"]["vs_baseline"]["files"]],
                         ["SKILL.md", "references/new.md", "references/old.md", "scripts/cli.mjs", "scripts/moved.txt"])
        self.assertEqual(demo["local"]["undeclared"], ["references/new.md", "references/old.md", "scripts/cli.mjs"])

    def test_pin_writes_the_old_text_of_an_http_upstream_into_the_repository(self):
        body = FEED_BASE.replace("intro text", "intro text (older still)").encode()
        older = self.box.root / "older.md"
        older.write_bytes(body)
        self.box.feed.bodies["/SKILL.md"] = body
        self.box.run("check", "feed")
        self.box.feed.bodies["/SKILL.md"] = harness.FEED_NEW.encode()
        result = self.box.run("pin", "feed", "--snapshot", f"SKILL.md={older}")
        self.assertEqual(result.code, 0, result)
        snapshot = self.box.registry.parent / self._baseline("feed")["snapshot"] / "SKILL.md"
        self.assertEqual(snapshot.read_bytes(), body)
        self.assertEqual(self._baseline("feed")["files"]["SKILL.md"]["sha256"], harness.sha256(body))
        feed = skill(self.box.run("check", "feed"), "feed")
        self.assertEqual(feed["status"], "update_available")

    def test_pin_needs_the_reference_or_the_snapshot(self):
        registry = json.loads(self.box.registry.read_text(encoding="utf-8"))
        for entry in registry["skills"][:2]:
            entry.pop("baseline")
        self.box.registry.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
        missing_ref = self.box.run("pin", "demo")
        self.assertEqual(missing_ref.code, 2)
        self.assertIn("--ref", missing_ref.errors()[0])
        missing_snapshot = self.box.run("pin", "feed")
        self.assertEqual(missing_snapshot.code, 2)
        self.assertIn("--snapshot", missing_snapshot.errors()[0])

    def test_local_skill_has_no_baseline_to_pin(self):
        result = self.box.run("pin", "homemade")
        self.assertEqual(result.code, 2)
        self.assertIn("没有上游基线", result.errors()[0])

    def test_absolute_path_in_the_registry_is_refused_before_anything_is_written(self):
        registry = json.loads(self.box.registry.read_text(encoding="utf-8"))
        registry["skills"][0]["repo_path"] = str(self.box.repo / "elsewhere")
        self.box.registry.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
        result = self.box.run("pin", "demo", "--ref", "v1.1.0")
        self.assertEqual(result.code, 2)
        self.assertIn("必须是相对路径", result.errors()[0])

    def _baseline(self, name):
        registry = json.loads(self.box.registry.read_text(encoding="utf-8"))
        return next(entry for entry in registry["skills"] if entry["name"] == name)["baseline"]
