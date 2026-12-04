"""The entry itself: help, version, the capability description, exit codes and output streams."""

import json
import subprocess
import unittest

import skill_update

from . import harness


def without_times(value):
    """The same JSON without the timestamps, which differ between two runs of one command."""
    if isinstance(value, dict):
        return {key: without_times(item) for key, item in value.items() if not key.endswith("_at")}
    if isinstance(value, list):
        return [without_times(item) for item in value]
    return value


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.box = harness.Sandbox()

    @classmethod
    def tearDownClass(cls):
        cls.box.close()

    def raw(self, *args, cwd=None) -> harness.Result:
        done = subprocess.run([harness.sys.executable, str(harness.LAUNCHER), *args], cwd=str(cwd or self.box.root),
                              env=self.box.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
        return harness.Result(done.returncode, done.stdout, done.stderr)

    def repo_args(self, *args) -> list:
        return self.box.argv(*args)[2:]

    def test_version_and_help(self):
        self.assertEqual(self.raw("--version").out.strip(), f"skill-update {skill_update.__version__}")
        help_text = self.raw("--help")
        self.assertEqual((help_text.code, help_text.err), (0, ""))
        for command in ("check", "candidate", "resolve", "verify", "install", "rollback", "pin", "tool"):
            self.assertIn(command, help_text.out)
        self.assertIn("tool schema", help_text.out)
        self.assertEqual(self.raw("tool", "--help").code, 0)

    def test_no_command_is_a_usage_error(self):
        result = self.raw("--repo", str(self.box.repo), "--home", str(self.box.state))
        self.assertEqual(result.code, 2)
        self.assertIn("usage", result.err.lower())

    def test_schema_needs_no_repository_and_prints_one_json_object(self):
        for request in (("tool", "schema"), ("--output", "json", "tool", "schema")):
            result = self.raw("--repo", str(self.box.root / "no-repository"), "--home", str(self.box.root / "no-state"), *request)
            self.assertEqual((result.code, result.err), (0, ""), request)
            schema = json.loads(result.out)
            self.assertEqual(sorted(schema), ["command", "data", "errors", "success", "warnings"])
            self.assertEqual((schema["command"], schema["success"]), ("tool schema", True))
        self.assertFalse((self.box.root / "no-state").exists())

    def test_schema_describes_every_command_with_its_flags(self):
        schema = json.loads(self.raw("tool", "schema").out)["data"]
        self.assertEqual((schema["cli"], schema["version"]), ("skill-update", skill_update.__version__))
        for field in ("package", "source", "coverage", "invocation", "tools"):
            self.assertTrue(schema[field], field)
        self.assertEqual(sorted(item["name"] for item in schema["tools"]),
                         ["candidate", "check", "install", "pin", "resolve", "rollback", "tool", "verify"])
        for item in schema["tools"]:
            name = item["name"]
            self.assertEqual(item["argv_example"][0], name)
            self.assertEqual(item["executor"], "local-cli")
            self.assertIn("mutating", item)
            self.assertIn(item["mutating"], (True, False))
            self.assertEqual(item["mutating"], name not in ("check", "tool"))
            properties = item["params_schema"]["properties"]
            self.assertTrue(set(item["params_schema"]["required"]) <= set(properties), name)
            self.assertEqual(item["argv_example"][0], name)
            help_text = self.raw(name, "--help").out
            for parameter in properties.values():
                flag = parameter["cli_flag"]
                if flag != "positional":
                    self.assertIn(flag, help_text, (name, flag))

    def test_schema_refuses_to_print_a_description_of_another_version(self):
        path = harness.SCRIPTS / "skill_update/capabilities.json"
        saved = path.read_bytes()
        try:
            schema = json.loads(saved.decode("utf-8"))
            schema["data"]["version"] = "0.0.0"
            path.write_text(json.dumps(schema, ensure_ascii=False), encoding="utf-8")
            result = self.raw("tool", "schema")
        finally:
            path.write_bytes(saved)
        self.assertEqual((result.code, result.out), (1, ""))
        self.assertIn("不一致", result.err)

    def test_success_prints_json_only_on_stdout_and_errors_go_to_stderr(self):
        result = self.box.run("check", "nosuch")
        self.assertEqual(result.code, 2)
        self.assertEqual(json.loads(result.out)["success"], False)
        self.assertTrue(result.err.strip().endswith("登记里没有技能 nosuch"))
        result = self.box.run("check", "demo")
        self.assertEqual((result.code, result.err), (0, ""))

    def test_output_json_is_another_spelling_of_json(self):
        def checked(*args) -> dict:
            result = self.box.run(*args)
            self.assertEqual((result.code, result.err), (0, ""), result)
            return without_times(json.loads(result.out)["data"])

        self.assertEqual(checked("--output", "json", "check", "demo"), checked("check", "demo"))
        after = self.raw(*self.repo_args("check", "demo", "--output", "json"))
        self.assertEqual((after.code, after.err), (0, ""))
        self.assertEqual(sorted(json.loads(after.out)), ["command", "data", "errors", "success", "warnings"])
        self.assertEqual(self.raw("check", "demo", "--output", "yaml").code, 2)

    def test_a_malformed_command_line_explains_itself_on_stderr_and_prints_nothing_on_stdout(self):
        for args in (("tool", "nonsense"), ("tool",), ("check", "--no-such-flag"), ("install", "x", "--target", "y")):
            result = self.raw(*args)
            self.assertEqual(result.code, 2, args)
            self.assertEqual(result.out, "", args)
            self.assertTrue(result.err.startswith("usage: skill-update"), args)

    def test_launcher_is_executable_and_runs_from_any_directory(self):
        self.assertTrue(harness.os.access(str(harness.LAUNCHER), harness.os.X_OK))
        result = self.raw("--repo", str(self.box.repo), "--home", str(self.box.state), "--json", "check", "homemade",
                          cwd=self.box.home)
        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(json.loads(result.out)["data"]["summary"]["local"], 1)

    def test_launcher_sets_the_repository_from_the_environment(self):
        import os
        env = {**self.box.env, "SKILL_UPDATE_REPO": str(self.box.repo), "SKILL_UPDATE_HOME": str(self.box.state)}
        done = subprocess.run([harness.sys.executable, str(harness.LAUNCHER), "--json", "check", "homemade"],
                              cwd=str(self.box.home), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8"))
        self.assertEqual(json.loads(done.stdout)["data"]["repo"], str(self.box.repo))

    def test_running_the_tool_leaves_no_bytecode_in_the_repository(self):
        self.assertEqual(self.box.run("check").code, 0)
        self.assertEqual(self.box.run("tool", "schema").code, 0)
        self.assertEqual([str(path) for path in harness.SCRIPTS.rglob("__pycache__")], [])
        self.assertEqual([str(path) for path in harness.SCRIPTS.rglob("*.pyc")], [])
