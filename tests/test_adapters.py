"""Harness hook inputs, outputs, session state and project installation."""

from contextlib import redirect_stdout
from io import StringIO
import json
import shlex
import subprocess
import tomllib
import unittest
from unittest.mock import patch

from coglib import adapter
from coglib.contract import ADAPTER_TEXTS
from tests import DaemonTestCase, IsolatedTestCase, PROCESS_TIMEOUT, ROOT


BIND_TOOL = "mcp__coglib__bind_library"
LIBRARY_ID = "L-EXAMPLE"
NAME = "研究"
BRIEF = "The attention brief."
BOUND = f"Bound to library {LIBRARY_ID} ({NAME})."
PENDING = f"Waiting for takeover approval: {LIBRARY_ID} ({NAME})"


def hook(harness):
    return ROOT / "adapters" / harness / "coglib-hook"


def text_block(text):
    return {"type": "text", "text": text}


def context(event, text):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


class BindResultTests(unittest.TestCase):
    def test_successful_results(self):
        structured = {"status": "bound", "library_id": LIBRARY_ID}
        for result in (
            structured,
            {"structuredContent": structured, "content": [text_block("different text")]},
            {"content": [text_block(BOUND)]},
            [{"type": "image"}, text_block(BOUND)],
            BOUND,
            f"{BOUND}\n<coglib:review_alert>Review alert</coglib:review_alert>",
            f"Bound to library {LIBRARY_ID} (A (name)\nwith two lines).",
        ):
            with self.subTest(result=result):
                self.assertEqual(adapter.parse_bind_result(result), LIBRARY_ID)

    def test_pending_and_invalid_results(self):
        structured = {"status": "pending_approval", "library_id": LIBRARY_ID}
        for result in (
            structured,
            {"structuredContent": structured, "content": [text_block(BOUND)]},
            {"content": [text_block(PENDING)]},
            [text_block(PENDING), text_block(BOUND)],
            PENDING,
            {"isError": True, "content": [text_block(BOUND)]},
            {"status": "bound", "library_id": ""},
            {"status": "bound", "library_id": 3},
            {"content": [None, {"type": "text", "text": {}}]},
            f"Error: {BOUND}",
            "Bound to library",
            [],
            None,
        ):
            with self.subTest(result=result):
                self.assertIsNone(adapter.parse_bind_result(result))


class AdapterHookTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        brief_provider = patch.object(adapter, "get_brief", side_effect=self.brief)
        list_provider = patch.object(adapter, "list_libraries", return_value=[])
        self.get_brief = brief_provider.start()
        self.list_libraries = list_provider.start()
        self.addCleanup(brief_provider.stop)
        self.addCleanup(list_provider.stop)

    @staticmethod
    def brief(workspace, library_id):
        return {"library_id": library_id, "library_name": NAME, "brief": BRIEF}

    def run_hook(self, harness, command, payload):
        stdin = StringIO(json.dumps(payload))
        stdout = StringIO()
        with patch("sys.stdin", stdin), redirect_stdout(stdout):
            self.assertEqual(adapter.main(harness, [command, "--workspace", str(self.workspace)]), 0)
        return stdout.getvalue()

    def post_bind(self, harness, result=BOUND, tool_name=BIND_TOOL):
        return self.run_hook(harness, "post-tool-use", {
            "session_id": "session-1", "tool_name": tool_name, "tool_response": result,
            "transcript_path": str(self.workspace / "missing-transcript"),
        })

    def test_binding_records_are_atomic_and_isolated_by_harness_and_key(self):
        with patch.object(adapter.time, "time", return_value=123):
            adapter.record_binding(self.workspace, "claude-code", "session-1", LIBRARY_ID)
        sessions = self.workspace / ".coglib" / "adapters" / "claude-code" / "sessions"
        record = {"library_id": LIBRARY_ID, "recorded_at": 123}
        self.assertEqual(json.loads((sessions / "session-1.json").read_bytes()), record)
        self.assertEqual(adapter.lookup_binding(self.workspace, "claude-code", "session-1"), record)
        self.assertIsNone(adapter.lookup_binding(self.workspace, "codex", "session-1"))
        self.assertIsNone(adapter.lookup_binding(self.workspace, "claude-code", "session-2"))
        adapter.record_binding(self.workspace, "claude-code", "../escape", "L-TRAVERSAL")
        adapter.record_binding(self.workspace, "claude-code", ".._escape", "L-LITERAL")
        self.assertFalse((sessions.parent / "escape.json").exists())
        self.assertEqual(len(list(sessions.iterdir())), 3)
        self.assertEqual(adapter.lookup_binding(self.workspace, "claude-code", "../escape")["library_id"],
                         "L-TRAVERSAL")
        with patch.object(adapter.os, "replace", side_effect=OSError("Interrupted write")):
            with self.assertRaises(OSError):
                adapter.record_binding(self.workspace, "claude-code", "session-1", "L-UNWRITTEN")
        self.assertEqual(adapter.lookup_binding(self.workspace, "claude-code", "session-1"), record)
        self.assertEqual(len(list(sessions.iterdir())), 3)
        with patch.object(adapter.time, "time", return_value=124):
            adapter.record_binding(self.workspace, "claude-code", "session-1", "L-UPDATED")
        self.assertEqual(json.loads((sessions / "session-1.json").read_bytes()),
                         {"library_id": "L-UPDATED", "recorded_at": 124})

    def test_claude_post_tool_use(self):
        self.assertEqual(self.post_bind("claude-code", PENDING), "")
        self.assertIsNone(adapter.lookup_binding(self.workspace, "claude-code", "session-1"))
        self.assertEqual(self.post_bind("claude-code", tool_name="mcp__coglib__view_index"), "")
        self.get_brief.assert_not_called()
        result = self.post_bind("claude-code", {"content": [text_block(BOUND)]})
        self.assertEqual(json.loads(result), context("PostToolUse", BRIEF))
        self.get_brief.assert_called_once_with(self.workspace, LIBRARY_ID)

    def test_claude_session_start(self):
        self.post_bind("claude-code")
        resume = ADAPTER_TEXTS["resume"].format(library_name=NAME, library_id=LIBRARY_ID)
        for source in ("compact", "resume", "startup", "clear"):
            with self.subTest(source=source):
                result = self.run_hook("claude-code", "session-start", {"session_id": "session-1", "source": source})
                if source in ("compact", "resume"):
                    self.assertEqual(json.loads(result), context("SessionStart", f"{resume}\n\n{BRIEF}"))
                else:
                    self.assertEqual(result, "")
        self.assertEqual(self.run_hook("claude-code", "session-start", {
            "session_id": "unknown", "source": "resume",
        }), "")

    def test_claude_pre_compact(self):
        self.post_bind("claude-code")
        expected = ADAPTER_TEXTS["precompact"].format(library_name=NAME, library_id=LIBRARY_ID)
        for trigger in ("manual", "auto"):
            result = self.run_hook("claude-code", "pre-compact", {"session_id": "session-1", "trigger": trigger})
            self.assertEqual(result, expected)
        self.assertEqual(self.run_hook("claude-code", "pre-compact", {"session_id": "unknown"}), "")

    def test_codex_post_tool_use_and_session_start(self):
        structured = {"status": "bound", "library_id": LIBRARY_ID}
        self.assertEqual(json.loads(self.post_bind("codex", structured)), context("PostToolUse", BRIEF))
        self.assertEqual(self.post_bind("codex", {"status": "pending_approval", "library_id": "L-OTHER"}), "")
        resume = ADAPTER_TEXTS["resume"].format(library_name=NAME, library_id=LIBRARY_ID)
        for source in ("resume", "compact"):
            result = self.run_hook("codex", "session-start", {"session_id": "session-1", "source": source})
            self.assertEqual(json.loads(result), context("SessionStart", f"{resume}\n\n{BRIEF}"))
        self.assertEqual(self.run_hook("codex", "session-start", {"session_id": "session-1", "source": "startup"}), "")

    def test_hook_handles_provider_failure(self):
        self.get_brief.side_effect = subprocess.TimeoutExpired("coglib-admin", 3)
        self.assertEqual(self.post_bind("claude-code"), "")
        self.assertEqual(adapter.lookup_binding(self.workspace, "claude-code", "session-1")["library_id"],
                         LIBRARY_ID)

    def agy_hook(self, args=None, conversation="conversation-1", **payload):
        command = "pre-invocation" if args is None else "post-tool-use"
        if args is not None:
            payload.setdefault("toolCall", {"name": "coglib_coglib/bind_library", "args": args})
        return json.loads(self.run_hook("agy", command, {
            "conversationId": conversation, "transcriptPath": str(self.workspace / "missing-transcript"), **payload,
        }))

    @staticmethod
    def library(library_id=LIBRARY_ID, *, created_at="2026-11-28T00:00:00Z", status="bound", liveness="online"):
        return {
            "library_id": library_id, "library_name": NAME, "created_at": created_at,
            "binding_status": status, "session_liveness": liveness,
        }

    def test_agy_waits_for_online_binding_then_injects_once(self):
        self.assertEqual(self.agy_hook({"library_id": LIBRARY_ID}), {})
        self.list_libraries.assert_not_called()
        self.assertEqual(self.agy_hook(conversation="other"), {})
        self.list_libraries.return_value = [self.library(status="unbound", liveness=None)]
        self.assertEqual(self.agy_hook(), {})
        self.list_libraries.return_value = [self.library(liveness="offline")]
        self.assertEqual(self.agy_hook(), {})
        self.get_brief.assert_not_called()
        self.list_libraries.return_value = [self.library()]
        self.assertEqual(self.agy_hook(), {"injectSteps": [{"systemMessage": {"systemMessage": BRIEF}}]})
        self.assertEqual(self.agy_hook(), {})
        self.get_brief.assert_called_once_with(self.workspace, LIBRARY_ID)

    def test_agy_expires_old_bind_calls(self):
        with patch.object(adapter.time, "time", return_value=100):
            self.assertEqual(self.agy_hook({"library_id": LIBRARY_ID}), {})
        self.list_libraries.return_value = [self.library()]
        with patch.object(adapter.time, "time", return_value=100 + 30 * 60 + 1):
            self.assertEqual(self.agy_hook(), {})
        path = self.workspace / ".coglib" / "adapters" / "agy" / "sessions" / "conversation-1.json"
        self.assertFalse(path.exists())
        self.list_libraries.assert_not_called()

    def test_agy_resolves_latest_library_by_name(self):
        self.assertEqual(self.agy_hook({"name": NAME}), {})
        self.assertEqual(self.agy_hook(), {})
        latest = self.library("L-NEW", created_at="2026-11-28T01:00:00Z")
        self.list_libraries.return_value = [latest | {"session_liveness": "offline"}, self.library()]
        self.assertEqual(self.agy_hook(), {})
        self.get_brief.assert_not_called()
        self.list_libraries.return_value = [latest, self.library()]
        self.assertEqual(self.agy_hook(), {"injectSteps": [{"systemMessage": {"systemMessage": BRIEF}}]})
        self.get_brief.assert_called_once_with(self.workspace, "L-NEW")

    def test_agy_reads_bind_args_from_a_lazy_call_mcp_tool_wrapper(self):
        for args in (
            {"server": "coglib_coglib", "tool": "bind_library", "arguments": {"library_id": LIBRARY_ID}},
            {"name": "coglib_coglib/bind_library", "arguments": json.dumps({"library_id": LIBRARY_ID})},
            json.dumps({"tool": "bind_library", "arguments": {"library_id": LIBRARY_ID}}),
        ):
            with self.subTest(args=args):
                self.get_brief.reset_mock()
                self.assertEqual(self.agy_hook({}, toolCall={"name": "call_mcp_tool", "args": args}), {})
                self.list_libraries.return_value = [self.library()]
                self.assertEqual(self.agy_hook(), {"injectSteps": [{"systemMessage": {"systemMessage": BRIEF}}]})
                self.list_libraries.return_value = []
        self.assertEqual(self.agy_hook({}, toolCall={"name": "call_mcp_tool",
                                                  "args": {"tool": "view_index", "arguments": {}}}, conversation="x"), {})
        self.assertFalse((self.workspace / ".coglib" / "adapters" / "agy" / "sessions" / "x.json").exists())

    def test_agy_ignores_other_tools_and_failed_bind_calls(self):
        self.assertEqual(self.agy_hook({}, toolCall={"name": "another_tool", "args": {}}), {})
        self.assertEqual(self.agy_hook({"library_id": LIBRARY_ID}, error="bind failed"), {})
        self.assertEqual(self.agy_hook(), {})
        self.list_libraries.assert_not_called()

    def test_malformed_stdin_exits_with_noop_for_every_hook(self):
        commands = {
            "claude-code": ("post-tool-use", "session-start", "pre-compact"),
            "codex": ("post-tool-use", "session-start"),
            "agy": ("post-tool-use", "pre-invocation"),
        }
        for harness, events in commands.items():
            for event in events:
                with self.subTest(harness=harness, event=event):
                    result = subprocess.run(
                        [str(hook(harness)), event, "--workspace", str(self.workspace)], input="{broken",
                        capture_output=True, text=True, timeout=PROCESS_TIMEOUT,
                    )
                    self.assertEqual((result.returncode, result.stdout, result.stderr),
                                     (0, "{}" if harness == "agy" else "", ""))


class AdapterInstallTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.workspace = self.workspace / "a workspace's files"
        self.project = self.temp / "project"
        self.project.mkdir()

    def install(self, harness):
        result = subprocess.run(
            [str(hook(harness)), "install", "--project", str(self.project), "--workspace", str(self.workspace)],
            cwd=self.temp, capture_output=True, text=True, timeout=PROCESS_TIMEOUT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def install_twice(self, harness, *files):
        self.install(harness)
        first = tuple(path.read_bytes() for path in files)
        self.install(harness)
        self.assertEqual(tuple(path.read_bytes() for path in files), first)

    def assert_handler(self, handler, harness, command):
        self.assertEqual(handler["type"], "command")
        self.assertEqual(shlex.split(handler["command"]),
                         [str(hook(harness)), command, "--workspace", str(self.workspace)])

    def assert_anchor(self, path, prefix):
        expected = f"<!-- coglib:begin -->\n{ADAPTER_TEXTS['rules_anchor']}\n<!-- coglib:end -->"
        contents = path.read_bytes().decode()
        self.assertTrue(contents.startswith(prefix))
        self.assertEqual(contents.count(expected), 1)

    def test_claude_settings_and_rules(self):
        path = self.project / ".claude" / "settings.json"
        path.parent.mkdir()
        hook_entry = {"type": "command", "command": "./unrelated"}
        other_groups = [{"matcher": "Write", "hooks": [hook_entry]}]
        original = {
            "permissions": {"allow": ["Read"]}, "hooks": {
                "PreToolUse": other_groups,
                "PostToolUse": [{"matcher": BIND_TOOL, "hooks": [hook_entry]}],
            },
        }
        path.write_text(json.dumps(original), encoding="utf-8")
        rules = self.project / "CLAUDE.md"
        rules.write_bytes(b"# Project rules\r\n\r\nKeep this text.\r\n")
        self.install_twice("claude-code", path, rules)
        settings = json.loads(path.read_bytes())
        self.assertEqual(settings["permissions"], original["permissions"])
        self.assertEqual(settings["hooks"]["PreToolUse"], other_groups)
        post, = settings["hooks"]["PostToolUse"]
        self.assertEqual(post["matcher"], BIND_TOOL)
        old, new = post["hooks"]
        self.assertEqual(old, hook_entry)
        self.assert_handler(new, "claude-code", "post-tool-use")
        for event, matcher, command in (
            ("SessionStart", "compact|resume", "session-start"),
            ("PreCompact", "manual|auto", "pre-compact"),
        ):
            group, = settings["hooks"][event]
            self.assertEqual(group["matcher"], matcher)
            entry, = group["hooks"]
            self.assert_handler(entry, "claude-code", command)
        self.assert_anchor(rules, "# Project rules\r\n\r\nKeep this text.\r\n")

    def test_codex_hooks_config_and_rules(self):
        hooks = self.project / ".codex" / "hooks.json"
        hooks.parent.mkdir()
        config = hooks.with_name("config.toml")
        original = b'# Project configuration\r\nmodel = "existing"\r\n[mcp_servers.other]\r\ncommand = "other"'
        config.write_bytes(original)
        rules = self.project / "AGENTS.md"
        self.install_twice("codex", hooks, config, rules)
        self.assertTrue(config.read_bytes().startswith(original))
        parsed = tomllib.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(parsed, {"model": "existing", "mcp_servers": {
            "other": {"command": "other"},
            "coglib": {"command": str(ROOT / "coglib" / "bin" / "coglib-mcp"),
                       "args": ["--workspace", str(self.workspace)]},
        }})
        registered = json.loads(hooks.read_bytes())["hooks"]
        self.assertEqual(set(registered), {"PostToolUse", "SessionStart"})
        for event, matcher, command in (
            ("PostToolUse", BIND_TOOL, "post-tool-use"),
            ("SessionStart", "resume|compact", "session-start"),
        ):
            group, = registered[event]
            self.assertEqual(group["matcher"], matcher)
            entry, = group["hooks"]
            self.assert_handler(entry, "codex", command)
        self.assert_anchor(rules, "")

    def test_codex_preserves_existing_mcp_registration(self):
        config = self.project / ".codex" / "config.toml"
        config.parent.mkdir()
        original = b'[mcp_servers."coglib"]\ncommand = "existing"\n'
        config.write_bytes(original)
        self.install("codex")
        self.assertEqual(config.read_bytes(), original)

    def test_agy_merges_named_hook_set_and_preserves_gemini_rules(self):
        hooks = self.project / ".agent" / "hooks.json"
        hooks.parent.mkdir()
        guard = {
            "enabled": True,
            "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "./guard"}]}],
        }
        hooks.write_text(json.dumps({"researcher-guard": guard}), encoding="utf-8")
        rules = self.project / "GEMINI.md"
        rules.write_text("# Existing rules\nPreserve these.", encoding="utf-8")
        self.install_twice("agy", hooks, rules)
        config = json.loads(hooks.read_bytes())
        self.assertEqual(config["researcher-guard"], guard)
        registered = config["coglib-adapter"]
        self.assertTrue(registered["enabled"])
        post, = registered["PostToolUse"]
        self.assertEqual(post["matcher"], "bind_library|call_mcp_tool")
        post_handler, = post["hooks"]
        invocation, = registered["PreInvocation"]
        self.assert_handler(post_handler, "agy", "post-tool-use")
        self.assert_handler(invocation, "agy", "pre-invocation")
        self.assert_anchor(rules, "# Existing rules\nPreserve these.")


class AdapterDaemonTests(DaemonTestCase):
    def test_claude_hook_fetches_real_brief_after_mcp_bind(self):
        self.start()
        mcp = self.mcp(result_channel=None)
        mcp.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "adapter-test", "version": "1"}})
        mcp.send("notifications/initialized", notification=True)
        binding = mcp.tool("bind_library", {"name": NAME})
        self.assertFalse(binding["isError"], binding)
        library_id, = (row["library_id"] for row in self.admin("list")["libraries"])
        result = subprocess.run(
            [str(hook("claude-code")), "post-tool-use", "--workspace", str(self.workspace)],
            input=json.dumps({"session_id": "real-session", "tool_name": BIND_TOOL, "tool_response": binding}),
            capture_output=True, text=True, timeout=PROCESS_TIMEOUT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), context("PostToolUse", self.admin("brief", library_id)["brief"]))
