"""`install`: one step for a project that has no list yet, also from another program's button."""
import json
import shlex
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_plan import PLAN, Case  # noqa: E402


class Install(Case):
    def setUp(self):
        super().setUp()
        self.settings = self.root / ".claude" / "settings.local.json"

    def files(self):
        return {str(p.relative_to(self.root)): p.read_bytes() for p in self.root.rglob("*") if p.is_file() and ".git" not in p.relative_to(self.root).parts}

    def test_one_step_and_the_next_conversation_is_recorded_by_the_line_it_wrote(self):
        self.assertEqual(self.mp("install", "--check")["state"], "ready")
        self.assertEqual(self.files(), {}, "looking changes nothing")
        got = self.mp("install", "--by", "dana")
        self.assertEqual((got["state"], got["new"]), ("installed", True))
        self.assertEqual(self.mp("install", "--check"), {"ok": True, "root": str(self.root), "state": "installed", "connected": True})
        hooks = json.loads(self.settings.read_text(encoding="utf-8"))["hooks"]
        line = hooks["UserPromptSubmit"][0]["hooks"][0]["command"]
        said = {"hook_event_name": "UserPromptSubmit", "session_id": "session-aaaa", "cwd": str(self.root), "prompt": "the export button does nothing"}
        exe, script = shlex.split(line)
        self.assertEqual(Path(script), PLAN / "hook.py")
        subprocess.run([sys.executable, script], input=json.dumps(said), text=True, capture_output=True, encoding="utf-8", env=self.env, check=True)
        self.assertEqual(self.db("select text from requests"), [("the export button does nothing",)])
        off = {k[5:] for k, v in self.db("select key, value from plan_meta where key like 'rule.%'") if v == "off"}
        self.assertEqual(off, {"proof", "approval", "hand_edits", "held_note", "two_each"})
        self.assertEqual(self.git("status", "--short"), "", "nothing of it reaches the project's git")
        conf = json.loads((self.tmp / "home" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(Path(conf["command"]), PLAN / "mp.py")

    def test_what_was_in_the_settings_stays_and_a_second_time_adds_nothing(self):
        self.settings.parent.mkdir()
        mine = {"permissions": {"allow": ["Bash(ls)"]}, "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}], "PreToolUse": []}}
        self.settings.write_text(json.dumps(mine), encoding="utf-8")
        self.mp("install")
        got = json.loads(self.settings.read_text(encoding="utf-8"))
        self.assertEqual((got["permissions"], got["hooks"]["Stop"][0], len(got["hooks"]["Stop"])), (mine["permissions"], mine["hooks"]["Stop"][0], 2))
        was = self.settings.read_bytes()
        self.assertFalse(self.mp("install")["new"])
        self.assertEqual(self.settings.read_bytes(), was)
        moved = json.loads(was)
        moved["hooks"]["Stop"][1]["hooks"][0]["command"] = 'python3 "/gone/plan/hook.py"'
        self.settings.write_text(json.dumps(moved), encoding="utf-8")
        self.assertFalse(self.mp("install", "--check")["connected"], "a line to a place that is not this command's")
        self.mp("install")
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8")), json.loads(was), "it is replaced, not added to")

    def test_a_list_that_is_there_is_left_alone(self):
        (self.root / "docs").mkdir()
        (self.root / "docs" / "MASTER_PLAN.md").write_text("# mine\n\n### TASK-001: One\n", encoding="utf-8")
        was = self.files()
        self.assertEqual(self.mp("install", "--check")["state"], "has_list")
        self.no("install", says="already has a task list")
        self.assertEqual(self.files(), was)

    def test_settings_it_cannot_change_safely_stop_it_before_anything_is_written(self):
        self.settings.parent.mkdir()
        for bad in ("{ not json", '{"hooks": []}', '[1]', '{"hooks": {"Stop": "x"}}'):
            self.settings.write_text(bad, encoding="utf-8")
            self.no("install", says="cannot be read as settings")
        self.settings.write_text("{}", encoding="utf-8")
        self.git("add", "-f", ".claude/settings.local.json")
        self.no("install", says="is committed in this project's git")
        self.assertEqual(list(self.files()), [str(Path(".claude") / "settings.local.json")])

    def test_a_folder_without_git(self):
        other = self.tmp / "plain"
        other.mkdir()
        self.no("--cwd", str(other), "install", says="not a git project")
        self.assertEqual(list(other.iterdir()), [])

    def test_a_board_can_find_the_command_before_anything_is_installed(self):
        conf = self.tmp / "home" / "config.json"
        self.mp("setup")
        self.assertEqual(Path(json.loads(conf.read_text(encoding="utf-8"))["command"]), PLAN / "mp.py")
        other = self.tmp / "mp.py"
        other.write_text("", encoding="utf-8")
        conf.write_text(json.dumps({"command": str(other)}), encoding="utf-8")
        self.mp("setup")
        self.assertEqual(json.loads(conf.read_text(encoding="utf-8"))["command"], str(other), "one that is there is not replaced by looking")

    def test_the_plugin_for_every_project_brings_its_own_hooks(self):
        plugins = self.tmp / "user" / ".claude" / "plugins"
        (plugins / "new" / "plan").mkdir(parents=True)
        (plugins / "new" / "plan" / "hook.py").write_text("", encoding="utf-8")
        entry = {"scope": "user", "installPath": str(plugins / "new")}
        (plugins / "installed_plugins.json").write_text(json.dumps({"plugins": {"master-plan@master-plan": [entry]}}), encoding="utf-8")
        self.assertTrue(self.mp("install")["connected"])
        self.assertFalse(self.settings.exists())


if __name__ == "__main__":
    unittest.main()
