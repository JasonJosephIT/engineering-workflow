import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from argparse import Namespace

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("workflow", ROOT / "workflow.py")
workflow = importlib.util.module_from_spec(spec)
spec.loader.exec_module(workflow)


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.project = self.base / "project with spaces"
        self.project.mkdir()
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)

    def tearDown(self):
        self.tmp.cleanup()

    def cli(self, *args, success=True, stdin=None, cwd=None):
        r = subprocess.run([sys.executable, "-B", str(ROOT / "workflow.py"), *args],
                           capture_output=True, text=True, input=stdin, cwd=cwd or ROOT)
        if success:
            self.assertEqual(r.returncode, 0, r.stderr)
        else:
            self.assertNotEqual(r.returncode, 0)
        return r

    def install(self, *args):
        return self.cli("install", "--project", str(self.project), "--platform", "all", *args)

    def test_package_integrity_and_version(self):
        self.assertEqual(workflow.verify()["version"], "0.10.0")
        with self.assertRaises(ValueError):
            workflow.verify(expected="99.0.0")

    def test_npm_package_matches_version_and_ships_locked_files(self):
        package = json.loads((ROOT / "package.json").read_text())
        self.assertEqual(package["version"], (ROOT / "VERSION").read_text().strip())
        shipped = tuple(f.rstrip("/") for f in package["files"])
        for name in workflow.read_json(ROOT / "workflow.lock.json")["files"]:
            self.assertTrue(name in shipped or name.split("/")[0] in shipped
                            or name in ("README.md", "LICENSE"), name)

    def test_claude_plugin_manifest_matches_package_and_hooks_run(self):
        version = (ROOT / "VERSION").read_text().strip()
        manifest = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())
        market = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())
        self.assertEqual(manifest["version"], version)
        self.assertEqual(market["plugins"][0]["version"], version)
        for folder in manifest["skills"]:
            self.assertTrue(list((ROOT / folder).rglob("SKILL.md")), folder)
        hooks = json.loads((ROOT / "hooks/hooks.json").read_text())["hooks"]
        self.assertEqual(set(hooks), {"SessionStart", "PreToolUse", "PostToolUse", "Stop"})
        command = hooks["PreToolUse"][0]["hooks"][0]["command"]
        self.assertIn("${CLAUDE_PLUGIN_ROOT}/workflow.py", command)
        shell = command.replace("python3", sys.executable, 1)
        bad = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(self.project),
                          "tool_input": {"command": "rm -rf /"}})
        r = subprocess.run(shell, shell=True, capture_output=True, text=True, input=bad,
                           env={**os.environ, "CLAUDE_PLUGIN_ROOT": str(ROOT)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_dry_run_does_not_write(self):
        self.install("--dry-run")
        self.assertFalse((self.project / ".engineering-workflow").exists())
        self.assertFalse((self.project / "AGENTS.md").exists())

    def test_install_preserves_instructions_and_unrelated_settings(self):
        (self.project / "AGENTS.md").write_text("Keep the payment checks.\n")
        config = self.project / ".claude/settings.json"
        config.parent.mkdir()
        config.write_text(json.dumps({"permissions": {"deny": ["Bash(sudo *)"]}, "env": {"CUSTOM": "preserve"}}))
        self.install()
        self.assertIn("Keep the payment checks.", (self.project / "AGENTS.md").read_text())
        parsed = json.loads(config.read_text())
        self.assertEqual(parsed["env"], {"CUSTOM": "preserve"})
        self.assertEqual(parsed["permissions"], {"deny": ["Bash(sudo *)"]})
        self.assertTrue(list((self.project / ".workflow-backups").glob("*/AGENTS.md")))
        self.assertEqual(len(list((self.project / ".agents/skills").iterdir())), 45)

    def test_idempotent_install_no_duplicate_hooks_or_blocks(self):
        self.install()
        self.install()
        for p in (self.project / "AGENTS.md", self.project / "CLAUDE.md", self.project / "GEMINI.md"):
            self.assertEqual(p.read_text().count(workflow.START), 1)
        for rel in (".claude/settings.json", ".codex/hooks.json", ".gemini/settings.json"):
            data = json.loads((self.project / rel).read_text())
            self.assertTrue(all(len(entries) == 1 for entries in data["hooks"].values()))
        agy_hooks = json.loads((self.project / ".agents/hooks.json").read_text())
        self.assertIn("engineering-workflow", agy_hooks)

    def test_tampering_fails_session(self):
        self.install()
        runtime = self.project / ".engineering-workflow"
        (runtime / "core/WORKFLOW.md").write_text("tampered")
        r = self.cli("session", "--project", str(self.project), "--platform", "codex", success=False)
        self.assertIn("integrity mismatch", r.stderr)

    def test_tampered_lock_rejected_even_with_updated_file_hash(self):
        self.install()
        runtime = self.project / ".engineering-workflow"
        p = runtime / "workflow.lock.json"
        lock = json.loads(p.read_text()); lock["version"] = "fake"
        p.write_text(json.dumps(lock))
        self.cli("session", "--project", str(self.project), "--platform", "codex", success=False)

    def test_nested_session_selects_project_pin(self):
        self.install()
        sub = self.project / "src/deep"; sub.mkdir(parents=True)
        r = self.cli("session", "--project", str(sub), "--platform", "gemini")
        self.assertEqual(json.loads(r.stdout)["selection"], "project pin")

    def test_nested_install_normalizes_to_git_root(self):
        sub = self.project / "src"; sub.mkdir()
        self.cli("install", "--project", str(sub), "--platform", "codex")
        self.assertTrue((self.project / ".engineering-workflow/install.json").exists())
        self.assertFalse((sub / ".engineering-workflow").exists())

    def test_hook_merge_preserves_unrelated_sibling(self):
        prior = {"hooks": {"Stop": [{"hooks": [
            {"command": "python3 /old/workflow.py hook --platform codex"},
            {"command": "audit-tool"}]}]}}
        result = workflow.merge_hooks(prior, {"Stop": [{"hooks": [{"command": "new-hook"}]}]})
        self.assertEqual([h["command"] for e in result["hooks"]["Stop"] for h in e["hooks"]],
                         ["audit-tool", "new-hook"])

    def test_project_pin_executes_pinned_implementation(self):
        self.install()
        runtime = self.project / ".engineering-workflow"
        code = runtime / "workflow.py"
        code.write_text('print("selected-project-implementation")\n')
        lock = json.loads((runtime / "workflow.lock.json").read_text())
        lock["files"]["workflow.py"] = workflow.digest(code.read_bytes())
        (runtime / "workflow.lock.json").write_bytes(workflow.encoded(lock))
        state = json.loads((runtime / "install.json").read_text())
        state["lock_sha256"] = workflow.digest((runtime / "workflow.lock.json").read_bytes())
        (runtime / "install.json").write_bytes(workflow.encoded(state))
        r = self.cli("session", "--project", str(self.project), "--platform", "codex")
        self.assertEqual(r.stdout.strip(), "selected-project-implementation")

    def test_global_hook_yields_to_project_hook(self):
        self.install()
        r = self.cli("hook", "--platform", "codex", stdin=json.dumps({
            "hook_event_name": "SessionStart", "cwd": str(self.project)}))
        self.assertEqual(json.loads(r.stdout), {})

    def test_unmanaged_conflict_fails_before_writes(self):
        p = self.project / ".agents/skills/aew-ponytail"
        p.mkdir(parents=True); (p / "SKILL.md").write_text("mine")
        self.cli("install", "--project", str(self.project), "--platform", "all", success=False)
        self.assertEqual((p / "SKILL.md").read_text(), "mine")
        self.assertFalse((self.project / "AGENTS.md").exists())

    def test_persistent_config_failure_restores_previous_runtime(self):
        self.install()
        runtime = self.project / ".engineering-workflow"
        marker = runtime / "recovery-marker"
        marker.write_text("old-runtime")
        before = (self.project / "CLAUDE.md").read_bytes()
        atomic = workflow.write_atomic

        def fail_config(path, content):
            if path.name == "settings.json":
                raise PermissionError("persistent config-write failure")
            return atomic(path, content)

        args = Namespace(scope="project", project=str(self.project), home=str(self.base),
            platform="all", expected=None, headroom=False, adhd=False, wool=False, dry_run=False, replace_overlap=False)
        with patch.object(workflow, "write_atomic", side_effect=fail_config):
            with self.assertRaises(PermissionError):
                workflow.install(args)
        self.assertEqual(marker.read_text(), "old-runtime")
        self.assertEqual((self.project / "CLAUDE.md").read_bytes(), before)
        workflow.verify(runtime)

    def test_user_install_and_overlap_replacement(self):
        home = self.base / "home"; (home / ".claude").mkdir(parents=True)
        (home / ".codex").mkdir()
        c = home / ".claude/settings.json"
        c.write_text(json.dumps({"enabledPlugins": {"headroom@market": True, "unrelated@market": True,
                                                    "i-have-adhd@i-have-adhd": True},
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                {"type": "command", "command": "/bin/headroom init hook ensure"},
                {"type": "command", "command": "keep-unrelated-hook"}]}]}}))
        t = home / ".codex/config.toml"
        t.write_text('[plugins."headroom@market"]\nenabled = true\n[plugins."keep@market"]\nenabled = true\n')
        self.cli("install", "--scope", "user", "--home", str(home), "--platform", "all", "--replace-overlap")
        data = json.loads(c.read_text())
        self.assertFalse(data["enabledPlugins"]["headroom@market"])
        self.assertFalse(data["enabledPlugins"]["i-have-adhd@i-have-adhd"])
        self.assertTrue(data["enabledPlugins"]["unrelated@market"])
        hooks = str(data["hooks"])
        self.assertIn("keep-unrelated-hook", hooks)
        self.assertNotIn("/bin/headroom init", hooks)
        import tomllib
        d = tomllib.loads(t.read_text())
        self.assertFalse(d["plugins"]["headroom@market"]["enabled"])
        self.assertTrue(d["plugins"]["keep@market"]["enabled"])

    def test_adhd_ruleset_injected_only_when_installed_with_flag(self):
        def start():
            r = subprocess.run([sys.executable, "-B", str(self.project / ".engineering-workflow/workflow.py"),
                "hook", "--platform", "claude"], input=json.dumps({"hook_event_name": "SessionStart",
                "cwd": str(self.project)}), text=True, capture_output=True, check=True)
            return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.install("--adhd")
        context = start()
        self.assertIn('"adhd": "always-on ruleset injected"', context)
        self.assertIn("ADHD MODE ACTIVE", context)
        self.assertNotIn("name: aew-i-have-adhd", context)
        self.assertTrue((self.project / ".claude/skills/aew-i-have-adhd").is_symlink())
        self.install()
        self.assertNotIn("ADHD MODE", start())

    def test_reinstall_accepts_git_symlink_placeholder_files(self):
        # Git on Windows (core.symlinks=false) checks committed skill links out as files holding the link text.
        self.install()
        link = self.project / ".claude/skills/aew-autopilot"
        target = Path(os.readlink(link)).as_posix()
        link.unlink()
        link.write_text(target)
        self.install()
        self.assertFalse(link.is_symlink())
        self.assertEqual(link.read_text(), target)

    def test_reinstall_removes_pre_aew_links_and_keeps_unrelated_ones(self):
        self.install()
        claude, agents = self.project / ".claude/skills", self.project / ".agents/skills"
        old = claude / "ew-autopilot"  # a pre-0.10.0 link to the same skill
        old.symlink_to(os.readlink(claude / "aew-autopilot"), target_is_directory=True)
        stand_in = agents / "ew-autopilot"  # Git's plain-file stand-in for a committed pre-0.10.0 link
        stand_in.write_text(Path(os.readlink(agents / "aew-autopilot")).as_posix())
        mine = claude / "ew-mine"  # an ew- name that is not a workflow skill
        mine.mkdir()
        other = claude / "ew-fable"  # an ew- name of a workflow skill, but a real folder: not ours
        other.mkdir()
        self.install()
        self.assertFalse(old.exists() or old.is_symlink())
        self.assertFalse(stand_in.exists())
        self.assertTrue((claude / "aew-autopilot").is_symlink())
        self.assertTrue(mine.is_dir() and other.is_dir())

    @unittest.skipUnless(os.name == "nt", "junctions are Windows-only")
    def test_windows_user_install_uses_and_accepts_junctions(self):
        import _winapi
        home = self.base / "home"; (home / ".claude").mkdir(parents=True)
        self.cli("install", "--scope", "user", "--home", str(home), "--platform", "claude")
        link = home / ".claude/skills/aew-autopilot"
        self.assertTrue(workflow.is_junction(link))
        self.assertTrue((link / "SKILL.md").is_file())
        old = home / ".claude/skills/ew-autopilot"  # a pre-0.10.0 junction under the old name
        _winapi.CreateJunction(str(home / ".engineering-workflow/skills/autopilot"), str(old))
        self.cli("install", "--scope", "user", "--home", str(home), "--platform", "claude")
        self.assertFalse(workflow.is_junction(old) or old.exists())
        self.assertTrue(workflow.is_junction(link))
        self.assertTrue((home / ".engineering-workflow/skills/autopilot/SKILL.md").is_file())

    def test_wool_rules_injected_only_when_installed_with_flag(self):
        def start():
            r = subprocess.run([sys.executable, "-B", str(self.project / ".engineering-workflow/workflow.py"),
                "hook", "--platform", "claude"], input=json.dumps({"hook_event_name": "SessionStart",
                "cwd": str(self.project)}), text=True, capture_output=True, check=True)
            return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.install("--wool")
        context = start()
        self.assertIn('"wool": "verification and docs optional"', context)
        self.assertIn("WOOL MODE ACTIVE", context)
        self.install()
        self.assertNotIn("WOOL MODE", start())

    def test_guard_allow_and_block_all_platform_protocols(self):
        for platform, event, tool in (("claude", "PreToolUse", "Bash"),
                                      ("codex", "PreToolUse", "exec_command"),
                                      ("gemini", "BeforeTool", "run_shell_command")):
            safe = {"hook_event_name": event, "tool_name": tool, "cwd": str(self.project),
                    "tool_input": {"command": "git status"}}
            self.assertEqual(workflow.hook(platform, safe), {})
            safe["tool_input"] = {"command": "rm -rf /"}
            result = workflow.hook(platform, safe)
            self.assertNotIn("rm -rf", json.dumps(result))
            if platform == "gemini": self.assertEqual(result["decision"], "deny")
            else: self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        agy_safe = {"workspacePaths": [str(self.project)],
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}
        self.assertEqual(workflow.hook("agy", agy_safe, event="PreToolUse"), {"decision": "ask"})
        agy_bad = {"workspacePaths": [str(self.project)],
                   "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /"}}}
        agy_res = workflow.hook("agy", agy_bad, event="PreToolUse")
        self.assertNotIn("rm -rf", json.dumps(agy_res))
        self.assertEqual(agy_res["decision"], "deny")

    def test_agy_hooks_preserve_orca_and_handle_lifecycle(self):
        home = self.base / "agy-home"
        orca_cfg = home / ".gemini/config/hooks.json"
        orca_cfg.parent.mkdir(parents=True)
        orca_cfg.write_text(json.dumps({"orca-status": {"Stop": [{"type": "command", "command": "orca-stop"}]}}))
        self.cli("install", "--scope", "user", "--home", str(home), "--platform", "agy")
        merged = json.loads(orca_cfg.read_text())
        self.assertIn("orca-status", merged)
        self.assertIn("engineering-workflow", merged)
        start = workflow.hook("agy", {"workspacePaths": [str(self.project)]}, event="SessionStart")
        self.assertIn("verified", start["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(workflow.hook("agy", {"workspacePaths": [str(self.project)]}, event="Stop"), {"decision": ""})
        self.cli("goal", "set", "approved agy task", "--project", str(self.project))
        self.assertEqual(workflow.hook("agy", {"workspacePaths": [str(self.project)],
                                               "terminationReason": "USER_CANCELED"}, event="Stop"), {"decision": ""})
        cont = workflow.hook("agy", {"workspacePaths": [str(self.project)],
                                     "terminationReason": "NO_TOOL_CALL"}, event="Stop")
        self.assertEqual(cont["decision"], "continue")

    def test_goal_continuations_are_bounded_and_pausing_stops(self):
        self.cli("goal", "set", "approved task", "--project", str(self.project))
        data = {"hook_event_name": "Stop", "cwd": str(self.project)}
        for _ in range(30): self.assertEqual(workflow.hook("codex", data)["decision"], "block")
        self.assertIn("systemMessage", workflow.hook("codex", data))
        self.assertEqual(workflow.hook("codex", data), {})
        state = json.loads(workflow.goal_path(self.project).read_text())
        self.assertEqual(state["status"], "needs-attention")
        self.cli("goal", "resume", "--project", str(self.project))
        self.cli("goal", "pause", "--project", str(self.project))
        self.assertEqual(workflow.hook("codex", data), {})

    def test_complete_requires_evidence(self):
        self.cli("goal", "set", "approved task", "--project", str(self.project))
        self.cli("goal", "complete", "--project", str(self.project), success=False)
        self.cli("goal", "complete", "--project", str(self.project), "--evidence", "suite: 12 passed")
        self.assertEqual(json.loads(workflow.goal_path(self.project).read_text())["status"], "complete")

    def test_gemini_goal_protocol_and_subagent_filter(self):
        self.cli("goal", "set", "approved task", "--project", str(self.project))
        data = {"hook_event_name": "AfterAgent", "cwd": str(self.project)}
        self.assertEqual(workflow.hook("gemini", {**data, "agent_id": "child"}), {})
        self.assertEqual(workflow.hook("gemini", data)["decision"], "deny")

    def test_secret_warning_never_echoes_matches(self):
        secret = "AKIA" + "Z" * 16
        p = self.project / "example.py"
        p.write_text('access_key = "' + secret + '"\n')
        result = workflow.hook("codex", {"hook_event_name": "PostToolUse", "cwd": str(self.project),
                                          "tool_input": {"file_path": str(p)}})
        self.assertNotIn(secret, json.dumps(result))
        self.assertIn("potential credential", json.dumps(result))

    def test_generated_project_hook_works_from_nested_directory_with_spaces(self):
        self.install()
        deep = self.project / "src"; deep.mkdir()
        command = json.loads((self.project / ".codex/hooks.json").read_text())["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        result = subprocess.run(command, shell=True, cwd=deep, input=json.dumps({
            "hook_event_name": "SessionStart", "cwd": str(deep)}), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertIn("verified", output["hookSpecificOutput"]["additionalContext"])

    def project_hook_commands(self):
        """(platform, event, command) for every project hook registration the installer wrote."""
        found = []
        agy = json.loads((self.project / ".agents/hooks.json").read_text())["engineering-workflow"]
        for event, entries in agy.items():
            for entry in entries:
                for h in entry.get("hooks", [entry]):
                    found.append(("agy", event, h["command"]))
        for platform, rel in (("claude", ".claude/settings.json"), ("codex", ".codex/hooks.json"),
                              ("gemini", ".gemini/settings.json")):
            for event, entries in json.loads((self.project / rel).read_text())["hooks"].items():
                found.extend((platform, event, h["command"]) for e in entries for h in e["hooks"])
        return found

    def hook_payload(self, platform, event):
        if platform == "agy":
            data = {"workspacePaths": [str(self.project)]}
            if event == "PreToolUse": data["toolCall"] = {"name": "run_command", "args": {"CommandLine": "git status"}}
            return data
        data = {"hook_event_name": event, "cwd": str(self.project)}
        if event in ("PreToolUse", "BeforeTool"): data.update(tool_name="Bash", tool_input={"command": "git status"})
        if event in ("PostToolUse", "AfterTool"): data.update(tool_name="Bash", tool_input={})
        return data

    def test_project_hooks_need_no_shell_and_run_from_agents_dir(self):
        # Agy runs hooks from .agents/ with no POSIX shell; Windows cmd.exe and argv runners never expand $(...).
        old = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command":
            'python3 "$(git rev-parse --show-toplevel)/.engineering-workflow/workflow.py" hook --platform claude'}]}]}}
        (self.project / ".claude").mkdir()
        (self.project / ".claude/settings.json").write_text(json.dumps(old))
        self.install()
        commands = self.project_hook_commands()
        self.assertEqual(len(commands), 16)
        for platform, event, command in commands:
            self.assertNotIn("$", command)
            self.assertNotIn("git rev-parse", command)
            self.assertIn("workflow.py", command)
            self.assertIn(" hook --platform " + platform, command)
            result = subprocess.run(shlex.split(command), cwd=self.project / ".agents", text=True,
                                    capture_output=True, input=json.dumps(self.hook_payload(platform, event)))
            self.assertEqual(result.returncode, 0, (platform, event, result.stderr))
            output = json.loads(result.stdout)
            if event == "SessionStart":
                self.assertIn("verified", json.dumps(output))

    def test_project_hook_runs_under_every_available_shell(self):
        self.install()
        deep = self.project / "src/deep"; deep.mkdir(parents=True)
        command = next(c for p, e, c in self.project_hook_commands() if p == "claude" and e == "SessionStart")
        runners = [("default shell", lambda: {"args": command, "shell": True})]
        for name in ("pwsh", "powershell"):
            if shutil.which(name):
                runners.append((name, lambda n=name: {"args": [shutil.which(n), "-NoProfile", "-NonInteractive",
                                                               "-Command", command]}))
        bash = shutil.which("bash")
        if bash and "system32" not in bash.lower():  # skip the WSL launcher on Windows
            runners.append(("bash", lambda: {"args": [bash, "-c", command]}))
        for name, runner in runners:
            for cwd in (self.project, self.project / ".agents", deep):
                result = subprocess.run(**runner(), cwd=cwd, text=True, capture_output=True,
                                        input=json.dumps({"hook_event_name": "SessionStart", "cwd": str(cwd)}))
                self.assertEqual(result.returncode, 0, (name, str(cwd), result.stderr))
                self.assertIn("verified", json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"])

    def test_project_hook_without_runtime_fails_closed(self):
        command = workflow.hook_config("codex", None, "project", False)["PreToolUse"][0]["hooks"][0]["command"]
        # The filesystem root: a temp dir can sit under a home that has its own user install.
        result = subprocess.run(shlex.split(command), cwd=self.project.anchor, text=True, capture_output=True, input="{}")
        self.assertEqual(result.returncode, 2)
        self.assertIn("no .engineering-workflow/workflow.py", result.stderr)

    def test_user_hook_path_is_quoted_for_every_shell(self):
        self.assertEqual(workflow.command_path(Path("/home/me/.engineering-workflow/workflow.py")),
                         "/home/me/.engineering-workflow/workflow.py")
        spaced = workflow.command_path(Path(str(self.project / "workflow.py")))
        self.assertNotIn("\\", spaced)
        self.assertTrue(spaced.startswith(("'", '"')))

    def test_docs_reports_missing_tools_without_claiming_refresh(self):
        data = workflow.docs(self.project)
        self.assertEqual(data["graph"], "absent")
        self.assertFalse(data["tracker_configured"])
        with self.assertRaises(ValueError): workflow.docs(self.project, refresh=True)

    def fake_graphify(self):
        """A stand-in CLI that writes a tiny graph.json into graphify-out/ and logs its calls."""
        bin_dir = self.base / "bin"; bin_dir.mkdir(exist_ok=True)
        tool = bin_dir / "graphify"
        tool.write_text("#!/usr/bin/env python3\nimport json,pathlib,sys\n"
            "pathlib.Path('graphify-out').mkdir(exist_ok=True)\n"
            "open(pathlib.Path(sys.argv[0]).parent/'calls','a').write(' '.join(sys.argv[1:])+'\\n')\n"
            "n=[{'id':f'n{i}','label':f'Node{i}','community':i%2,'community_name':['Core','UI'][i%2],"
            "'source_file':f'src/f{i%3}.py'} for i in range(8)]\n"
            "l=[{'source':'n0','target':f'n{i}'} for i in range(1,8)]\n"
            "json.dump({'nodes':n,'links':l},open('graphify-out/graph.json','w'))\n")
        tool.chmod(0o755)
        env = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "EW_GRAPH_STORE": str(self.base / "store")}
        return env, bin_dir / "calls"

    def commit_all(self, message):
        subprocess.run(["git", "-C", str(self.project), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.project), "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-q", "-m", message], check=True)

    def test_graph_overlay_builds_thin_map_and_keeps_heavy_graph_out_of_repo(self):
        env, calls = self.fake_graphify()
        (self.project / "a.py").write_text("x = 1\n"); self.commit_all("code")
        with patch.dict(os.environ, env):
            result = workflow.docs(self.project, refresh=True)
            out = self.project / "graphify-out"
            self.assertTrue(out.is_symlink())
            self.assertTrue(str(out.resolve()).startswith(str((self.base / "store").resolve())))
            self.assertIn("graphify-out", (self.project / ".gitignore").read_text())
            text = (self.project / "docs/map/MAP.md").read_text()
            self.assertIn("**Node0** (7)", text)
            self.assertIn("### Core (4)", text)
            self.assertIn("extract . --code-only", calls.read_text())
            self.assertEqual(result["graph"], "refreshed")
            self.commit_all("map")
            self.assertEqual(workflow.docs(self.project)["graph"], "fresh")
            (self.project / "a.py").write_text("x = 2\n"); self.commit_all("change")
            self.assertEqual(workflow.docs(self.project)["graph"], "stale")
            workflow.docs(self.project, refresh=True)
            self.assertIn("update .", calls.read_text())
            self.commit_all("map again")
            self.assertEqual(workflow.docs(self.project)["graph"], "fresh")

    def test_graph_legacy_directory_needs_explicit_migrate(self):
        env, _ = self.fake_graphify()
        legacy = self.project / "graphify-out"; legacy.mkdir()
        (legacy / "GRAPH_REPORT.md").write_text("old")
        (self.project / "a.py").write_text("x = 1\n"); self.commit_all("legacy")
        with patch.dict(os.environ, env):
            self.assertTrue(workflow.docs(self.project)["graph"].startswith("legacy"))
            with self.assertRaises(ValueError):
                workflow.docs(self.project, refresh=True)
            self.assertFalse(legacy.is_symlink())
            import graphmap
            graphmap.build(self.project, migrate=True)
            self.assertTrue(legacy.is_symlink())
            self.assertEqual((legacy / "GRAPH_REPORT.md").read_text(), "old")
            tracked = subprocess.run(["git", "-C", str(self.project), "ls-files", "graphify-out"],
                                     capture_output=True, text=True).stdout
            self.assertEqual(tracked, "")


    def test_workspaces_group_under_a_project(self):
        import graphmap
        env, _ = self.fake_graphify()
        self.assertEqual(graphmap.identity(self.project)["project"], "project-with-spaces")
        other = self.base / "hercules_platform"; other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        with patch.dict(os.environ, env):
            self.cli("workspace", "--project", str(self.project), "--of", "Hercules", "--name", "Herculean_plugin")
            graphmap.set_identity(other, "hercules")
            self.assertEqual(graphmap.identity(self.project),
                             {"project": "hercules", "workspace": "herculean-plugin", "declared": True})
            graphmap.build(other)
            graphmap.build(self.project)
            self.assertEqual(graphmap.store(self.project), self.base / "store/hercules/herculean-plugin")
            text = (self.project / "docs/map/MAP.md").read_text()
            self.assertIn("Project: **hercules** · workspace: **herculean-plugin** · other workspaces: hercules-platform", text)


    def test_graph_handoff_briefs_one_worker_per_workspace_without_spawning(self):
        import graphmap
        graphmap.set_identity(self.project, "hercules", "herculean")
        plan = graphmap.handoff(self.project, ["herculean", "hercules-platform"], "/wf/workflow.py")
        self.assertEqual([j["ao_project"] for j in plan["jobs"]], ["herculean", "hercules-platform"])
        self.assertIn("--harness mimo-code", plan["jobs"][0]["command"])
        self.assertNotIn("spawned", plan["jobs"][0])
        self.assertIn("python3 -B /wf/workflow.py graph --project .", plan["brief"])
        self.assertIn("workspace --project . --of hercules --name herculean", plan["brief"])
        self.assertIn("--name 'graph: herculean'", plan["jobs"][0]["command"])

    def test_map_uses_worker_labels(self):
        env, _ = self.fake_graphify()
        (self.project / "a.py").write_text("x = 1\n"); self.commit_all("code")
        (self.project / "docs/map").mkdir(parents=True)
        (self.project / "docs/map/labels.json").write_text('{"src/f0.py": "Session start"}')
        import graphmap
        with patch.dict(os.environ, env):
            graphmap.build(self.project)
        self.assertIn("### Session start", (self.project / "docs/map/MAP.md").read_text())


if __name__ == "__main__":
    unittest.main()
