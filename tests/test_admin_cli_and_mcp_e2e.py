"""Acceptance §VIII.3 and §VIII.7: public CLI and MCP subprocesses."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import pty
import socket
import sqlite3
import subprocess
from threading import Event, Thread, local
from unittest.mock import patch

from coglib import contract, daemon, render, store
from coglib.engine import LibraryEngine
from coglib.registry import Registry
from tests import (
    ADMIN, CONTRACT, EMPTY_BOARDS, ENTRY, ROOT, DaemonTestCase, IsolatedTestCase, PROCESS_TIMEOUT, TIMEOUT, db_rows,
    downgrade_to_v1,
)


CONCEPT_A = {"concept_ip": "A", "name": "A", "related_concepts": []}
AGY_SESSION_KEY = "antigravity.google/conversation_id"
OPENCODE_SESSION_KEY = "ai.opencode/sessionID"


class MCPEndToEndTests(DaemonTestCase):
    def assert_tool(self, frontend, name, args, *, code=None, meta=None):
        params = {"name": name, "arguments": args}
        if meta is not None:
            params["_meta"] = meta
        result = frontend.call("tools/call", params)
        self.assertEqual(set(result), {"content", "structuredContent", "isError"})
        self.assertIs(result["isError"], code is not None, result)
        text, = result["content"]
        self.assertEqual(set(text), {"type", "text"})
        self.assertEqual(text["type"], "text")
        payload = result["structuredContent"]
        self.assertIsInstance(payload, dict)
        json.dumps(payload, allow_nan=False)
        self.assertTrue(text["text"].strip())
        self.assertEqual(text["text"], render.render_tool_result(name, payload, is_error=(code is not None)))
        if code is not None:
            self.assert_error_payload(code, payload)
        return payload

    def exercise_stdio(self, framed):
        frontend = self.mcp(framed=framed)
        initialize = frontend.call("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "acceptance", "version": "1"},
        })
        self.assertEqual(initialize, {
            "protocolVersion": "2025-06-18",
            "serverInfo": {"name": "coglib", "version": CONTRACT["version"]},
            "capabilities": {"tools": {"listChanged": False}},
            "instructions": CONTRACT["initialize_instructions"],
        })
        frontend.send("notifications/initialized", notification=True)
        self.assertEqual(frontend.call("ping"), {})
        tools = frontend.call("tools/list")["tools"]
        readonly = {"coglib_guide", "list_libraries", "view_index", "search_entries", "list_reviews", "read_diary"}
        self.assertEqual(len(tools), len(CONTRACT["tools"]))
        self.assertEqual({tool["name"] for tool in tools if tool.get("annotations", {}).get("readOnlyHint") is True},
                         readonly)
        expected = {
            tool["name"]: {
                **{key: tool[key] for key in ("name", "description")},
                "inputSchema": contract.wire_input_schema(tool["inputSchema"]),
                **({"annotations": {"readOnlyHint": True}} if tool["name"] in readonly else {}),
            }
            for tool in contract.TOOLS
        }
        self.assertEqual({tool["name"]: tool for tool in tools}, expected)
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse({"oneOf", "anyOf", "allOf"} & tool["inputSchema"].keys(), tool["name"])
        self.assertEqual(self.assert_tool(frontend, "coglib_guide", {}), contract.build_guide_payload())
        invalid_params = contract.error("INVALID_ARGUMENT", field="params").to_payload()
        self.assertEqual(frontend.call("tools/call", []), {
            "content": [{"type": "text", "text": render.render_tool_result("", invalid_params, is_error=True)}],
            "structuredContent": invalid_params,
            "isError": True,
        })

        self.assertEqual(self.assert_tool(frontend, "view_index", {}, code="BINDING_REQUIRED")["details"], {})
        self.assertEqual(self.assert_tool(frontend, "list_libraries", {}), {"libraries": []})
        binding = self.assert_tool(frontend, "bind_library", {"name": "认识🙂"})
        self.assertEqual(binding, {"status": "bound", "library_name": "认识🙂", "library_id": binding["library_id"]})
        self.assertEqual(self.assert_tool(frontend, "create_concept", {
            "concept_ip": "A", "name": "A", "understanding": "主题",
        }), {"action": "create", "concept_ip": "A", "revision": 1, "concepts": [CONCEPT_A | {"entry_count": 0}]})
        fields = ENTRY | {"belief": "完整信念🙂", "confidence": "high"}
        receipt = self.assert_tool(frontend, "create_entry", {"entry_ip": "A-1", **fields})
        self.assertEqual(receipt, {
            "entry_ip": "A-1", "status": "create", "revision": 2, "references": [], "affected_references": [],
            "field_lengths": {field: len(fields[field]) for field in ("belief", "explanation", "evidence_chain")},
            "concepts": [CONCEPT_A | {"entry_count": 1}],
        })
        self.assertEqual(self.assert_tool(frontend, "query_entry", {"entry_ip": "A-1"}),
                         {"entry_ip": "A-1", "concept_ip": "A", **fields, "pending_reviews": [],
                          "inbound_references": [], "outbound_references": [], "concepts": [CONCEPT_A]})
        self.assertEqual(self.assert_tool(frontend, "search_entries", {"query": "original explanation"}), {
            "cursor": None, "concepts": [CONCEPT_A],
            "results": [{
                "entry_ip": "A-1", "concept_ip": "A", "belief": fields["belief"], "confidence": "high",
                "matched_fields": ["explanation"],
                "fragments": [{"field": "explanation", "text": fields["explanation"]}],
            }],
        })
        self.assertEqual(self.assert_tool(frontend, "query_entry", {"entry_ip": "A-7"},
                                          code="ENTRY_NOT_FOUND")["details"], {"entry_ip": "A-7"})
        invalid = self.assert_tool(frontend, "query_entry", {"entry_ip": "A-1\n"}, code="INVALID_ARGUMENT")
        self.assertEqual(invalid["details"]["field"], "arguments.entry_ip")
        out, err = frontend.process.communicate(timeout=TIMEOUT)
        self.assertEqual((frontend.process.returncode, out, err), (0, b"", b""))

    def test_newline_delimited_json(self):
        self.exercise_stdio(framed=False)

    def test_content_length_json(self):
        self.exercise_stdio(framed=True)

    def test_antigravity_conversations_are_isolated_and_resume_in_a_fresh_frontend(self):
        frontend = self.mcp()
        first_meta = {AGY_SESSION_KEY: "4ec663dc-a188-48dd-a7cb-b3defe23750b"}
        second_meta = {AGY_SESSION_KEY: "a-different-conversation"}
        requests = [
            frontend.send("tools/call", {"name": "bind_library", "arguments": {"name": name}, "_meta": meta})
            for name, meta in (("first", first_meta), ("second", second_meta))
        ]
        bindings = {}
        for _ in requests:
            envelope = frontend.read_response()
            result = envelope["result"]
            self.assertFalse(result["isError"], result)
            binding = result["structuredContent"]
            self.assertEqual(binding["status"], "bound")
            bindings[envelope["id"]] = binding["library_id"]
        first_id, second_id = (bindings[request] for request in requests)
        self.assertNotEqual(first_id, second_id)
        for meta, library_id, other_id in ((first_meta, first_id, second_id), (second_meta, second_id, first_id)):
            self.assertEqual(self.assert_tool(frontend, "view_index", {}, meta=meta)["library_id"], library_id)
            error = self.assert_tool(frontend, "bind_library", {"library_id": other_id},
                                     code="SESSION_ALREADY_BOUND", meta=meta)
            self.assertEqual(error["details"], {"library_id": library_id})
        out, err = frontend.process.communicate(timeout=TIMEOUT)
        self.assertEqual((frontend.process.returncode, out, err), (0, b"", b""))

        fresh = self.mcp()
        target = {"library_id": first_id}
        self.assertEqual(self.assert_tool(fresh, "view_index", {}, meta=first_meta)["library_id"], first_id)
        self.assertEqual(self.assert_tool(fresh, "bind_library", target, meta=first_meta)["status"], "bound")
        new_meta = {AGY_SESSION_KEY: "a-new-conversation"}
        pending = self.assert_tool(fresh, "bind_library", target, meta=new_meta)
        self.assertEqual(pending["status"], "pending_approval")
        self.assert_tool(fresh, "view_index", {}, code="BINDING_REQUIRED", meta=new_meta)

    def test_opencode_and_hashed_sessions_coexist_with_the_legacy_session(self):
        frontend = self.mcp()
        legacy_id = self.assert_tool(frontend, "bind_library", {"name": "anonymous"})["library_id"]
        registry = Registry(self.workspace)
        self.assertRegex(registry.get_library(legacy_id)["bound_session_id"], r"^S-[a-f0-9]{16}$")

        unicode_token, long_token = "会话🙂", "x" * 96
        cases = (
            (OPENCODE_SESSION_KEY, "ses_123", "opencode:ses_123"),
            (AGY_SESSION_KEY, unicode_token, "agy:sha256:" + sha256(unicode_token.encode("utf-8")).hexdigest()[:32]),
            (OPENCODE_SESSION_KEY, long_token, "opencode:sha256:" + sha256(long_token.encode("utf-8")).hexdigest()[:32]),
        )
        for key, token, session_id in cases:
            with self.subTest(session_id=session_id):
                binding = self.assert_tool(frontend, "bind_library", {"name": session_id}, meta={key: f" {token} "})
                self.assertEqual(binding["status"], "bound")
                library_id = binding["library_id"]
                self.assertEqual(registry.get_library(library_id)["bound_session_id"], session_id)
                self.assertEqual(self.assert_tool(frontend, "view_index", {}, meta={key: token})["library_id"], library_id)

        self.assertEqual(self.assert_tool(frontend, "view_index", {})["library_id"], legacy_id)
        self.assert_tool(frontend, "bind_library", {}, code="SESSION_ALREADY_BOUND")

    def test_part_bytes_through_stdio_with_fixed_diary_pages(self):
        lines = [str(n) * 1800 for n in range(6)]
        ip = "A" * 200
        focus_block = CONTRACT["board_texts"]["index_focus"].format(concept_ips=ip)
        for size, expected_parts in ((2048, 7), (None, 2), (36000, 1)):
            with self.subTest(part_bytes=size):
                frontend = self.mcp(part_bytes=size)
                library_id = self.assert_tool(frontend, "bind_library", {})["library_id"]
                self.assert_tool(frontend, "create_concept", {"concept_ip": ip, "name": "A", "understanding": "topic"})
                self.assertEqual(self.assert_tool(frontend, "set_focus", {"concept_ips": [ip]}), {"concept_ips": [ip]})
                self.assertEqual(self.admin("inspect", library_id)["focus"], [ip])
                for line in lines:
                    self.assert_tool(frontend, "write_diary", {"text": line})
                diary = self.assert_tool(frontend, "read_diary", {})
                self.assertEqual(diary["lines"], lines[:4])
                self.assertEqual(diary["next_line"], 5)
                page = self.assert_tool(frontend, "view_index", {})
                self.assertEqual(page.get("total_parts", 1), expected_parts)
                text = render.render_tool_result("view_index", page)
                for number in range(2, expected_parts + 1):
                    page = self.assert_tool(frontend, "view_index", {"cursor": page["cursor"]})
                    self.assertEqual(page["part"], number)
                    text += render.render_tool_result("view_index", page)
                self.assertFalse(page.get("cursor"))
                self.assertEqual(text.count(focus_block), 1)
                if size == 2048:
                    self.assertTrue(page["body"].startswith(focus_block))
                for line in lines:
                    self.assertEqual(text.count(line), 1)

    def test_rename_updates_subject_identity_and_replays_the_original_receipt_after_handoff(self):
        frontend = self.mcp()
        rename = {"name": "可复用认识🙂", "request_id": "rename-once"}
        self.assert_tool(frontend, "rename_library", rename, code="BINDING_REQUIRED")
        library_id = self.assert_tool(frontend, "bind_library", {})["library_id"]
        initial = self.assert_tool(frontend, "view_index", {})
        self.assertEqual(initial, {
            **EMPTY_BOARDS, "library_id": library_id, "library_name": None, "concepts": [], "pending_reviews": [],
        })
        for invalid in ({"name": "\t　"}, rename | {"library_id": library_id}):
            self.assert_tool(frontend, "rename_library", invalid, code="INVALID_ARGUMENT")
        path = self.library_path(library_id)
        self.assert_tool(frontend, "create_concept", {
            "concept_ip": "A", "name": "A", "understanding": "方法",
        })
        self.assert_tool(frontend, "create_entry", {
            "entry_ip": "A-1", "request_id": "write-once", **ENTRY,
        })
        before = self.admin("inspect", library_id)
        mru = db_rows(path, "SELECT family_ip, last_used_seq FROM families")
        binding = db_rows(self.registry_path, "SELECT bound_session_id, binding_generation FROM libraries")
        actor = binding[0][0]
        self.assert_tool(frontend, "rename_library", rename | {"request_id": "write-once"},
                         code="IDEMPOTENCY_CONFLICT")
        receipt = self.assert_tool(frontend, "rename_library", rename)
        self.assertEqual(receipt, {
            "status": "renamed", "library_id": library_id, "previous_name": None, "library_name": rename["name"],
        })
        self.assertEqual(self.admin("inspect", library_id), before | {"library_name": rename["name"]})
        self.assertEqual(db_rows(path, "SELECT value FROM meta WHERE key = 'library_name'"), [(rename["name"],)])
        self.assertEqual(db_rows(path, "SELECT family_ip, last_used_seq FROM families"), mru)
        self.assertEqual(db_rows(self.registry_path, "SELECT bound_session_id, binding_generation FROM libraries"),
                         binding)
        catalog = self.assert_tool(frontend, "list_libraries", {"query": rename["name"]})
        self.assertEqual(catalog, self.admin("list", "--query", rename["name"]))
        self.assertEqual([(row["library_id"], row["library_name"]) for row in catalog["libraries"]],
                         [(library_id, rename["name"])])
        index = self.assert_tool(frontend, "view_index", {})
        self.assertEqual(index, {key: (rename["name"] if key == "library_name" else before[key]) for key in initial})
        for db_path, table in ((path, "audit_log"), (self.registry_path, "registry_audit")):
            self.assertEqual(db_rows(db_path, f"SELECT actor, tool, action FROM {table} WHERE action = 'rename'"),
                             [(actor, "rename_library", "rename")])

        self.assertEqual(self.assert_tool(frontend, "rename_library", rename), receipt)
        self.assert_tool(frontend, "rename_library", rename | {"name": "冲突名称"}, code="IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.admin("inspect", library_id), before | {"library_name": rename["name"]})
        self.assertEqual([row["source"] for row in self.admin("log", library_id) if row["action"] == "rename"],
                         ["registry", "library"])
        successor = self.client()
        request = successor.call_tool("bind_library", {"library_id": library_id})
        self.admin("requests", "--request-id", request["request_id"], "--decision", "yes")
        self.assert_tool(frontend, "rename_library", rename, code="SESSION_REBOUND")
        self.admin("rename", library_id, "后续名称")
        self.assertEqual(successor.call_tool("rename_library", rename), receipt)
        self.assertEqual(successor.call_tool("view_index", {})["library_name"], "后续名称")

    def test_stdin_eof_expires_takeover_while_backend_rpc_is_blocked(self):
        registry = Registry(self.workspace)
        library_id = registry.create_library("S-offline")["library_id"]
        directory = daemon.runtime_dir(self.workspace)
        service = daemon.WorkspaceDaemon(registry, self.socket_path, Event())
        blocked, release = Event(), Event()
        original_tool = service.tool

        def tool(session_id, name, arguments):
            if name == "list_libraries":
                blocked.set()
                if not release.wait(PROCESS_TIMEOUT):
                    raise AssertionError("Test did not release the tool")
            return original_tool(session_id, name, arguments)

        with (patch.object(service, "tool", side_effect=tool),
              daemon._UnixServer(service, str(self.socket_path), admin_only=False) as server):
            server.server_bind()
            server.server_activate()
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                frontend = self.mcp()
                pending = self.assert_tool(frontend, "bind_library", {"library_id": library_id})
                request_id = pending["request_id"]
                self.assertEqual(registry.get_request(request_id)["status"], "pending")
                frontend.send("tools/call", {"name": "list_libraries"})
                self.assertTrue(blocked.wait(TIMEOUT))
                _, stderr = frontend.process.communicate(timeout=TIMEOUT)
                self.assertEqual((frontend.process.returncode, stderr), (0, b""))
                self.until(lambda: registry.get_request(request_id)["status"] == "expired", "takeover expiry")
            finally:
                release.set()
                server.shutdown()
                worker.join(TIMEOUT)
                (directory / "daemon.sock").unlink()


class AdminCLITests(DaemonTestCase):
    def test_diary_thresholds_print_and_apply_to_a_bound_session(self):
        owner, _ = self.library()
        self.assertEqual(self.admin("diary-thresholds"),
                         {"trigger_bytes": 21504, "buffer_bytes": 7168, "fallback_bytes": 7168})
        values = {"trigger_bytes": 100, "buffer_bytes": 10, "fallback_bytes": 40}
        self.assertEqual(self.admin("diary-thresholds", "--trigger-bytes", "100", "--buffer-bytes", "10",
                                    "--fallback-bytes", "40"), values)
        self.assertEqual(owner.call_tool("write_diary", {"text": "a" * 101}),
                         {"size_bytes": 101, "trigger_bytes": 100, "limit_bytes": 110, "fallback_bytes": 40})
        self.assertEqual(owner.call_tool("view_index", {})["diary"]["text"], "a" * 101)
        self.assert_error("DIARY_FULL", owner.call_tool, "write_diary", {"text": "a" * 9})
        self.assert_error("DIARY_NOT_ABSORBED", owner.call_tool, "close_diary", {})
        owner.call_tool("edit_diary", {"old_text": "a" * 101, "new_text": "a" * 40})
        owner.call_tool("close_diary", {})
        self.assertEqual(owner.call_tool("read_diary", {})["lines"], ["a" * 40])

    def interactive(self, *args, answer, code=None):
        master, slave = pty.openpty()
        try:
            process = self.spawn([str(ADMIN), "--workspace", str(self.workspace), "--json", *args],
                                 stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            os.close(slave)
            slave = None
            os.write(master, (answer + "\n").encode("utf-8"))
            out, err = process.communicate(timeout=PROCESS_TIMEOUT)
        finally:
            if slave is not None:
                os.close(slave)
            os.close(master)
        self.assertEqual(process.returncode, 0 if code is None else 1, (out, err))
        payload = json.loads(out)
        if code is not None:
            self.assertEqual(payload["code"], code, payload)
        return payload, err.decode("utf-8")

    def test_standing_section_does_not_start_daemon(self):
        expected = {"standing_section": contract.build_standing_section()}
        self.assertEqual(self.admin("standing-section"), expected)
        output = subprocess.check_output([str(ADMIN), "--workspace", str(self.workspace), "--json", "standing-section"],
                                         timeout=PROCESS_TIMEOUT)
        self.assertEqual(json.loads(output), expected)
        self.assertFalse(self.admin("status")["running"])
        self.assertFalse(self.socket_path.exists())
        self.assertFalse(self.admin_socket_path.exists())
        self.assertFalse(self.registry_path.exists())

    def test_status_list_inspect_entry_search_log_and_snapshot_have_zero_live_side_effects(self):
        offline = self.admin("status")
        self.assertFalse(offline["running"])
        self.assertFalse(self.registry_path.exists())
        owner, library_id = self.library(name="Read-only demo")
        self.seed(owner, belief="searchable live belief")
        engine = LibraryEngine(self.library_path(library_id), library_id)
        before = self.admin("inspect", library_id)
        before_mru = db_rows(engine.db_path, "SELECT family_ip, last_used_seq FROM families ORDER BY family_ip")
        audit = engine.admin_log()
        status = self.admin("status")
        self.assertTrue(status["running"])
        self.assertEqual((status["workspace"], status["libraries_count"], status["pending_requests_count"]),
                         (str(self.workspace), 1, 0))
        self.assertEqual(self.admin("list", "--query", "demo"),
                         owner.call_tool("list_libraries", {"query": "demo"}))
        self.assertEqual(self.admin("entry", library_id, "A-1"), engine.admin_entry("A-1"))
        self.assertEqual(self.admin("search", library_id, "SEARCHABLE belief", "--mode", "all_terms", "--concept-ip", "A"),
                         {"results": [{"entry_ip": "A-1", "concept_ip": "A", "belief": "searchable live belief",
                                       "confidence": "medium", "matched_fields": ["belief"], "fragments": []}],
                          "concepts": [CONCEPT_A], "cursor": None})
        self.assertEqual(self.admin("log", library_id, "--limit", "2"),
                         [{**row, "source": "library"} for row in reversed(audit[:2])])
        out = self.workspace / "manual-export.db"
        self.assertEqual(self.admin("snapshot", library_id, "--out", out),
                         {"library_id": library_id, "snapshot_path": str(out)})
        self.assertEqual(LibraryEngine(out, library_id).admin_inspect(), before)
        self.assertEqual(LibraryEngine(out, library_id).admin_log(), audit)
        self.assertEqual(self.admin("inspect", library_id), before)
        self.assertEqual(db_rows(engine.db_path, "SELECT family_ip, last_used_seq FROM families ORDER BY family_ip"),
                         before_mru)
        self.assertEqual(engine.admin_log(), audit)

    def test_rename_cli_updates_both_names_and_audits_without_snapshot_or_rebind(self):
        owner, library_id = self.library(name="旧\n名称")
        other, first_id = self.library(name="共享名称")
        other.close()
        self.admin("rename", "L-MISSING", "有效名称", code="LIBRARY_NOT_FOUND")
        self.admin("rename", library_id, " 　\t", code="INVALID_ARGUMENT")
        before = self.admin("inspect", library_id)
        result = subprocess.run(
            [str(ADMIN), "--workspace", str(self.workspace), "rename", library_id, "共享名称"],
            cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=PROCESS_TIMEOUT,
        )
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        self.assertEqual(result.stdout, f"{library_id}  旧\\n名称 -> 共享名称\n")
        warning = CONTRACT["duplicate_name_warning"]
        self.assertEqual(result.stderr, f"Warning  {warning} Libraries with this name: {first_id}.\n")
        self.assertEqual(owner.call_tool("view_index", {})["library_name"], "共享名称")
        self.assertEqual(self.admin("inspect", library_id), before | {"library_name": "共享名称"})

        receipt = self.admin("rename", library_id, "独立名称")
        self.assertEqual(receipt, {
            "status": "renamed", "library_id": library_id, "previous_name": "共享名称", "library_name": "独立名称",
        })
        duplicate = self.admin("rename", first_id, "独立名称")
        self.assertEqual(duplicate, {
            **receipt, "library_id": first_id, "duplicate_name_library_ids": [library_id],
            "duplicate_name_warning": warning,
        })
        self.assertEqual(owner.call_tool("view_index", {})["library_name"], "独立名称")
        self.assertEqual(list(self.snapshots.iterdir()), [])
        events = [row for row in self.admin("log", library_id) if row["action"] == "rename"]
        self.assertEqual(len(events), 4)
        for row in events:
            self.assertEqual((row["actor"], row["tool"]), ("admin", "rename_library"))
        row, = db_rows(self.registry_path, "SELECT library_name FROM libraries WHERE library_id = ?", (library_id,))
        self.assertEqual(row, ("独立名称",))
        self.assertEqual(db_rows(self.library_path(library_id), "SELECT value FROM meta WHERE key = 'library_name'"),
                         [("独立名称",)])

    def test_restore_older_snapshot_preserves_newer_subject_name_and_rename_receipt(self):
        owner, library_id = self.library(name="快照名称")
        self.seed(owner, belief="快照信条")
        snapshot = Path(self.admin("snapshot", library_id)["snapshot_path"])
        # Turn the snapshot into a genuine v1.0.1 library so restore must migrate it.
        downgrade_to_v1(snapshot)
        rename = {"name": "当前名称", "request_id": "rename-after-snapshot"}
        receipt = owner.call_tool("rename_library", rename)
        owner.call_tool("update_entry", {"entry_ip": "A-1", "belief": "新的信条"})
        self.admin("restore", library_id, snapshot, "--yes")
        index = owner.call_tool("view_index", {})
        inspected = self.admin("inspect", library_id)
        catalog, = self.admin("list")["libraries"]
        self.assertEqual({row["library_name"] for row in (index, inspected, catalog)}, {"当前名称"})
        self.assertEqual(index["concepts"][0]["entries"][0]["belief"], "快照信条")
        self.assertEqual(index["concepts"][0]["entries"][0]["confidence"], "medium")
        self.assertEqual(index["concepts"][0]["name"], "A")
        self.assertEqual(inspected["schema_version"], "2.2.0")
        self.assertEqual(owner.call_tool("rename_library", rename), receipt)
        self.assertEqual(db_rows(self.library_path(library_id), "SELECT value FROM meta WHERE key = 'library_name'"),
                         [("当前名称",)])

    def assert_decision(self, requester, args, decision_result, decision):
        library_id, request_id = args["library_id"], args["request_id"]
        if decision == "yes":
            self.assertEqual(decision_result, requester.call_tool("bind_library", args))
            self.assertEqual(decision_result["status"], "bound")
            self.assertEqual(decision_result["library_id"], library_id)
        else:
            self.assertEqual(decision_result, {"status": "denied", "request_id": request_id, "library_id": library_id})
            self.assert_error("BIND_APPROVAL_DENIED", requester.call_tool, "bind_library", args)

    def test_requests_noninteractive_yes_and_no(self):
        _, library_id = self.library(name="CLI approvals")
        self.admin("requests", "--decision", "yes", code="INVALID_ARGUMENT")
        self.admin("requests", "--request-id", "only", code="INVALID_ARGUMENT")
        for decision in ("no", "yes"):
            with self.subTest(decision=decision):
                requester = self.client()
                args = {"library_id": library_id, "reason": f"noninteractive {decision}"}
                result = requester.call_tool("bind_library", args)
                request_id = result["request_id"]
                args["request_id"] = request_id
                row, = self.admin("requests")["requests"]
                self.assertEqual((row["request_id"], row["reason"], row["requester_session_id"], row["session_liveness"]),
                                 (request_id, args["reason"], requester.session_id, "online"))
                self.assertTrue(row["created_at"])
                decided = self.admin("requests", "--request-id", request_id, "--decision", decision)
                self.assert_decision(requester, args, decided, decision)
                self.assertEqual(self.admin("requests"), {"requests": []})

    def test_requests_interactive_yes_and_no_and_prompt_identifies_request(self):
        owner, library_id = self.library(name="Interactive approval")
        owner.close()
        for decision in ("no", "yes"):
            with self.subTest(decision=decision):
                requester = self.client()
                reason = f"interactive reason {decision}"
                args = {"library_id": library_id, "reason": reason}
                args["request_id"] = requester.call_tool("bind_library", args)["request_id"]
                row, = self.admin("requests")["requests"]
                result, prompt = self.interactive("requests", answer=decision)
                for expected in (library_id, args["request_id"], requester.session_id, row["created_at"],
                                 "Interactive approval", "offline", reason, "[yes/no/skip]"):
                    self.assertIn(expected, prompt)
                decided, = result["decisions"]
                self.assert_decision(requester, args, decided, decision)

    def test_requests_escapes_terminal_controls_in_human_output_and_prompts(self):
        name = "name\x1b[31m\nnext"
        reason = "reason\r\t\x00\x7f\x9b31m"
        request_id = "request\x1b[2J\nnext"
        _, library_id = self.library(name=name)
        self.client().call_tool("bind_library", {"library_id": library_id, "reason": reason, "request_id": request_id})
        row, = self.admin("requests")["requests"]
        self.assertEqual((row["library_name"], row["reason"], row["request_id"]), (name, reason, request_id))

        result = subprocess.run([str(ADMIN), "--workspace", str(self.workspace), "requests"],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=TIMEOUT, check=True)
        decision, prompt = self.interactive("requests", answer="no")
        self.assertEqual(decision["decisions"][0]["request_id"], request_id)
        for output in (result.stdout, prompt):
            self.assertIn(r"name\x1b[31m\nnext", output)
            self.assertIn(r"reason\r\t\x00\x7f\x9b31m", output)
            self.assertIn(r"request\x1b[2J\nnext", output)
            self.assertFalse(any(ord(ch) < 32 or 0x7f <= ord(ch) <= 0x9f for ch in output.replace("\n", "")))
        self.assertEqual(len(result.stdout.splitlines()), 4)
        self.assertIn(r"request\x1b[2J\nnext [yes/no/skip]", prompt)

    def test_snapshot_out_refuses_existing_file_and_dangling_symlink(self):
        owner, library_id = self.library()
        self.seed(owner)
        out = self.workspace / "export.db"
        contents = b"keep this file"
        out.write_bytes(contents)
        self.admin("snapshot", library_id, "--out", out, code="INVALID_ARGUMENT")
        self.assertEqual(out.read_bytes(), contents)
        out.unlink()
        target = self.workspace / "missing.db"
        out.symlink_to(target)
        self.admin("snapshot", library_id, "--out", out, code="INVALID_ARGUMENT")
        self.assertEqual(out.readlink(), target)
        self.assertFalse(target.exists())
        out.unlink()
        out.symlink_to(out)
        self.admin("snapshot", library_id, "--out", out, code="INVALID_ARGUMENT")
        self.assertEqual(out.readlink(), out)
        self.assertEqual(list(self.workspace.glob(".snapshot-*")), [])

    def test_log_merges_activity_and_retains_registry_history_after_deletion(self):
        owner, library_id = self.library(name="History")
        self.seed(owner)
        for approval in ("no", "yes"):
            pending = self.client().call_tool("bind_library", {"library_id": library_id})
            self.admin("requests", "--request-id", pending["request_id"], "--decision", approval)
        self.admin("force-unbind", library_id, "--yes")
        self.library(name="Unrelated")
        log = self.admin("log", library_id)
        self.assertEqual([row["timestamp"] for row in log], sorted(row["timestamp"] for row in log))
        self.assertEqual([row["tool"] for row in log if row["source"] == "library"], ["create_concept", "create_entry"])
        registry_rows = [row for row in log if row["source"] == "registry"]
        self.assertEqual([row["action"] for row in registry_rows],
                         ["create_library", "request_takeover", "deny_request",
                          "request_takeover", "approve_request", "force_unbind"])
        self.assertTrue(all(row["summary"]["library_id"] == library_id for row in registry_rows))
        self.assertEqual(self.admin("log", library_id, "--limit", "3"), log[-3:])
        self.admin("delete-library", library_id, "--confirm-library-id", library_id)
        deleted_log = self.admin("log", library_id)
        self.assertEqual(deleted_log[:-1], registry_rows)
        self.assertEqual((deleted_log[-1]["source"], deleted_log[-1]["action"]), ("registry", "delete_library"))
        self.admin("log", "L-UNKNOWN", code="LIBRARY_NOT_FOUND")

    def test_admin_write_requires_confirmation_and_backs_up_before_audited_change(self):
        owner, library_id = self.library()
        self.seed(owner)
        engine = LibraryEngine(self.library_path(library_id), library_id)
        inspect, audit = engine.admin_inspect(), engine.admin_log()
        args = ("admin-write", library_id, "--action", "update", "--entry-ip", "A-1", "--belief", "admin edit")
        self.admin(*args, code="INVALID_ARGUMENT")
        _, refused_prompt = self.interactive(*args, answer="no", code="INVALID_ARGUMENT")
        self.assertIn("[yes/no]", refused_prompt)
        self.assertEqual(list(self.snapshots.iterdir()), [])
        self.assertEqual(engine.admin_inspect(), inspect)
        self.assertEqual(engine.admin_log(), audit)

        result = self.admin(*args, "--yes")
        backup = Path(result["backup_path"])
        self.assertEqual(backup.parent, self.snapshots)
        self.assertEqual(LibraryEngine(backup, library_id).admin_inspect(), inspect)
        self.assertEqual(LibraryEngine(backup, library_id).admin_log(), audit)
        self.assertEqual(result["revision"], inspect["revision"] + 1)
        self.assertEqual(engine.admin_entry("A-1")["belief"], "admin edit")
        latest, *past = engine.admin_log()
        self.assertEqual((latest["actor"], latest["tool"], latest["action"]), ("admin", "update_entry", "update"))
        self.assertEqual(past, audit)

    def test_force_unbind_requires_confirmation_backs_up_and_next_session_needs_approval(self):
        owner, library_id = self.library()
        self.seed(owner)
        registry = Registry(self.workspace)
        binding = registry.get_library(library_id)
        inspect = self.admin("inspect", library_id)
        self.admin("force-unbind", library_id, code="INVALID_ARGUMENT")
        self.assertEqual(registry.get_library(library_id), binding)
        self.assertEqual(list(self.snapshots.iterdir()), [])

        pending_client = self.client()
        pending = pending_client.call_tool("bind_library", {"library_id": library_id})
        result = self.admin("force-unbind", library_id, "--yes")
        self.assertEqual(result["binding_status"], "unbound")
        self.assertEqual(result["binding_generation"], binding["binding_generation"] + 1)
        backup = Path(result["backup_path"])
        self.assertEqual(backup.parent, self.snapshots)
        self.assertEqual(LibraryEngine(backup, library_id).admin_inspect(), inspect)
        self.assertEqual(self.admin("inspect", library_id), inspect)
        self.assertEqual(registry.get_library(library_id),
                         binding | {"bound_session_id": None, "binding_generation": result["binding_generation"]})
        row, = self.admin("list")["libraries"]
        self.assertEqual((row["binding_status"], row["session_liveness"]), ("unbound", None))
        self.assertEqual(db_rows(self.registry_path, "SELECT actor, action FROM registry_audit ORDER BY seq DESC LIMIT 1"),
                         [("admin", "force_unbind")])
        self.assert_error("SESSION_REBOUND", owner.call_tool, "view_index", {})
        self.assert_error("APPROVAL_EXPIRED", self.rpc, "admin_approve_request", request_id=pending["request_id"])
        fresh = self.client()
        next_request = fresh.call_tool("bind_library", {"library_id": library_id})
        self.assertEqual(next_request["status"], "pending_approval")
        self.assert_error("BINDING_REQUIRED", fresh.call_tool, "view_index", {})
        self.admin("requests", "--request-id", next_request["request_id"], "--decision", "yes")
        self.assertEqual(registry.get_library(library_id)["binding_generation"], result["binding_generation"] + 1)

    def test_restore_online_keeps_audit_and_idempotency_advances_generation_and_stales_cursor(self):
        owner, library_id = self.library()
        self.seed(owner, belief="original needle")
        owner.call_tool("create_entry", {"entry_ip": "A-2", **ENTRY, "belief": "another needle"})
        path = self.library_path(library_id)
        engine = LibraryEngine(path, library_id)
        # Pin a read transaction before a daemon write. The old and new views
        # then prove that the manual backup sees committed WAL contents.
        with closing(sqlite3.connect(path, timeout=TIMEOUT)) as observer:
            observer.execute("BEGIN")
            query = "SELECT belief FROM entries WHERE entry_number = 1"
            self.assertEqual(observer.execute(query).fetchone(), ("original needle",))
            owner.call_tool("update_entry", {"entry_ip": "A-1", "belief": "saved needle"})
            self.assertEqual(observer.execute(query).fetchone(), ("original needle",))
            self.assertGreater(path.with_name(path.name + "-wal").stat().st_size, 0)
            search = {"query": "needle", "limit": 1}
            saved_cursor = owner.call_tool("search_entries", search)["cursor"]
            snapshot = Path(self.admin("snapshot", library_id)["snapshot_path"])
            self.assertEqual(db_rows(snapshot, query), [("saved needle",)])
            observer.rollback()

            write = {"entry_ip": "A-1", "belief": "latest needle", "request_id": "post-snapshot"}
            receipt = owner.call_tool("update_entry", write)
            cursor = owner.call_tool("search_entries", search)["cursor"]
            self.assertIsNotNone(cursor)
            pre_restore = engine.admin_inspect()
            audit = engine.admin_log()
            records = db_rows(path, "SELECT * FROM idempotency_records")
            self.assertEqual(len(records), 1)
            inode = path.stat().st_ino
            self.admin("restore", library_id, snapshot, code="INVALID_ARGUMENT")
            self.assertEqual(engine.admin_inspect(), pre_restore)
            self.assertEqual(engine.admin_log(), audit)
            self.assertEqual(list(self.snapshots.iterdir()), [snapshot])

            restored = self.admin("restore", library_id, snapshot, "--yes")
            backup = Path(restored["backup_path"])
            self.assertEqual(backup.parent, self.snapshots)
            self.assertNotEqual(backup, snapshot)
            self.assertEqual(LibraryEngine(backup, library_id).admin_inspect(), pre_restore)
            self.assertEqual(db_rows(backup, query), [("latest needle",)])
            self.assertEqual(path.stat().st_ino, inode)
            self.assertEqual(observer.execute(query).fetchone(), ("saved needle",))

        after = engine.admin_inspect()
        saved = LibraryEngine(snapshot, library_id).admin_inspect()
        self.assertEqual(after, saved | {"content_generation": pre_restore["content_generation"] + 1})
        self.assertEqual(restored["revision"], saved["revision"])
        self.assertEqual(restored["content_generation"], after["content_generation"])
        latest, *past = engine.admin_log()
        self.assertEqual((latest["seq"], latest["actor"], latest["tool"], latest["action"]),
                         (audit[0]["seq"] + 1, "admin", "restore", "restore"))
        self.assertEqual(past, audit)
        self.assertEqual(db_rows(path, "SELECT * FROM idempotency_records"), records)
        self.assert_error("STALE_CURSOR", owner.call_tool, "search_entries", search | {"cursor": saved_cursor})
        self.assert_error("INVALID_CURSOR", owner.call_tool, "search_entries", search | {"cursor": cursor})
        self.assertEqual(owner.call_tool("update_entry", write), receipt)
        self.assertEqual(engine.admin_inspect(), after)
        self.assertEqual(engine.admin_entry("A-1")["belief"], "saved needle")
        self.assertEqual(engine.admin_log(), [latest, *past])

    def test_delete_library_requires_exact_id_and_keeps_prior_snapshot_and_registry_audit(self):
        owner, library_id = self.library(name="To delete")
        self.seed(owner, belief="backed up before deletion")
        path = self.library_path(library_id)
        inspect = self.admin("inspect", library_id)
        for opts in ((), ("--confirm-library-id", "wrong"), ("--confirm-library-id", library_id[:-1]),
                     ("--confirm-library-id", library_id + " ")):
            with self.subTest(options=opts):
                error = self.admin("delete-library", library_id, *opts, code="INVALID_ARGUMENT")
                self.assertEqual(error["details"]["field"], "confirm_library_id")
                self.assertTrue(path.exists())
                self.assertEqual(list(self.snapshots.iterdir()), [])
        _, refused_prompt = self.interactive("delete-library", library_id, answer=library_id[:-1],
                                             code="INVALID_ARGUMENT")
        self.assertIn(library_id, refused_prompt)
        self.assertTrue(path.exists())
        self.assertEqual(list(self.snapshots.iterdir()), [])
        result, prompt = self.interactive("delete-library", library_id, answer=library_id)
        self.assertIn(library_id, prompt)
        self.assertEqual(result["status"], "deleted")
        self.assertEqual(result["library_id"], library_id)
        backup = Path(result["backup_path"])
        self.assertEqual(backup.parent, self.snapshots)
        engine = LibraryEngine(backup, library_id)
        self.assertEqual(engine.admin_inspect(), inspect)
        self.assertEqual(engine.admin_entry("A-1")["belief"], "backed up before deletion")
        for suffix in ("", "-wal", "-shm", "-journal"):
            self.assertFalse(path.with_name(path.name + suffix).exists())
        self.assertEqual(self.admin("list"), {"libraries": []})
        self.assert_error("SESSION_REBOUND", owner.call_tool, "view_index", {})
        self.assertEqual(db_rows(self.registry_path, "SELECT * FROM libraries"), [])
        actor, action, details = db_rows(
            self.registry_path, "SELECT actor, action, details_json FROM registry_audit ORDER BY seq DESC LIMIT 1",
        )[0]
        self.assertEqual((actor, action, json.loads(details)),
                         ("admin", "delete_library", {"library_id": library_id, "library_name": "To delete"}))

    def test_delete_library_backs_up_before_tombstone_and_reconciles_interrupted_finalization(self):
        owner, library_id = self.library()
        self.seed(owner, belief="keep the backup")
        path = self.library_path(library_id)
        command = ("delete-library", library_id, "--confirm-library-id", library_id)
        with store.transaction(self.registry_path, write=True) as db:
            db.execute("""
                CREATE TRIGGER interrupt_tombstone BEFORE UPDATE OF status ON libraries
                WHEN new.status = 'deleting'
                BEGIN SELECT RAISE(ABORT, 'simulated interruption before tombstone'); END
            """)
        first = self.admin(*command, code="STORAGE_ERROR")
        self.assertIn("before tombstone", first["details"]["reason"])
        first_backup, = self.snapshots.iterdir()
        self.assertEqual(db_rows(first_backup, "SELECT belief FROM entries"), [("keep the backup",)])
        self.assertEqual(db_rows(self.registry_path, "SELECT status FROM libraries"), [("active",)])
        self.assertTrue(path.exists())

        with store.transaction(self.registry_path, write=True) as db:
            db.execute("DROP TRIGGER interrupt_tombstone")
            db.execute("""
                CREATE TRIGGER interrupt_finalization BEFORE DELETE ON libraries
                BEGIN SELECT RAISE(ABORT, 'simulated interruption before finalization'); END
            """)
        second = self.admin(*command, code="STORAGE_ERROR")
        self.assertIn("before finalization", second["details"]["reason"])
        self.assertEqual(db_rows(self.registry_path, "SELECT status, bound_session_id FROM libraries"),
                         [("deleting", None)])
        self.assertFalse(path.exists())
        self.assertEqual(self.admin("list"), {"libraries": []})
        self.assert_error("SESSION_REBOUND", owner.call_tool, "view_index", {})
        self.assertEqual(len(list(self.snapshots.iterdir())), 2)
        with store.transaction(self.registry_path, write=True) as db:
            db.execute("DROP TRIGGER interrupt_finalization")
        self.assertEqual(self.admin("stop-daemon")["status"], "stopped")
        self.start()
        self.assertEqual(db_rows(self.registry_path, "SELECT * FROM libraries"), [])
        self.assertEqual(db_rows(self.registry_path, "SELECT action FROM registry_audit WHERE action = 'delete_library'"),
                         [("delete_library",)])

    def test_failed_automatic_backup_aborts_each_guarded_command(self):
        owner, library_id = self.library()
        self.seed(owner)
        engine = LibraryEngine(self.library_path(library_id), library_id)
        saved = self.workspace / "export.db"
        self.admin("snapshot", library_id, "--out", saved)
        self.snapshots.rmdir()
        self.snapshots.write_text("file prevents creation of the backup directory", encoding="utf-8")
        before, audit = engine.admin_inspect(), engine.admin_log()
        registry_audit = db_rows(self.registry_path, "SELECT * FROM registry_audit")
        binding = db_rows(self.registry_path, "SELECT * FROM libraries")
        for command in (
            ("admin-write", library_id, "--action", "delete", "--entry-ip", "A-1", "--yes"),
            ("force-unbind", library_id, "--yes"),
            ("restore", library_id, saved, "--yes"),
            ("delete-library", library_id, "--confirm-library-id", library_id),
        ):
            with self.subTest(command=command[0]):
                error = self.admin(*command, code="STORAGE_ERROR")
                self.assertIn(str(self.snapshots), error["details"]["reason"])
                self.assertEqual(engine.admin_inspect(), before)
                self.assertEqual(engine.admin_log(), audit)
                self.assertEqual(db_rows(self.registry_path, "SELECT * FROM libraries"), binding)
                self.assertEqual(db_rows(self.registry_path, "SELECT * FROM registry_audit"), registry_audit)
                self.assertEqual(owner.call_tool("view_index", {})["concepts"][0]["entries"][0]["entry_ip"], "A-1")


class SnapshotPublicationTests(IsolatedTestCase):
    def test_concurrent_destination_survives_primary_and_fallback_publication(self):
        source = self.workspace / "source.db"
        store.init_library_db(source, "L-SOURCE", None)
        destination = self.workspace / "snapshot.db"
        link = os.link

        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                def publish(staged, target):
                    target.write_bytes(b"concurrent writer")
                    if fallback:
                        raise OSError(errno.EOPNOTSUPP, "hardlinks unsupported")
                    return link(staged, target)

                with patch.object(store.os, "link", side_effect=publish):
                    self.assert_error("INVALID_ARGUMENT", store.backup_sqlite_db, source, destination)
                self.assertEqual(destination.read_bytes(), b"concurrent writer")
                self.assertEqual(list(self.workspace.glob(".snapshot-*")), [])
                destination.unlink()

        with patch.object(store.os, "link", side_effect=OSError(errno.EOPNOTSUPP, "hardlinks unsupported")):
            self.assertEqual(store.backup_sqlite_db(source, destination), destination)
        self.assertEqual(db_rows(destination, "SELECT value FROM meta WHERE key = 'library_id'"), [("L-SOURCE",)])
        self.assertEqual(list(self.workspace.glob(".snapshot-*")), [])


class RestoreSerializationTests(IsolatedTestCase):
    def test_restore_drains_in_flight_reader_and_holds_later_reader_until_restore_completes(self):
        registry = Registry(self.workspace)
        service = daemon.WorkspaceDaemon(registry, self.temp / "run" / "unused.sock", Event())
        server, peer = socket.socketpair()
        self.addCleanup(server.close)
        self.addCleanup(peer.close)
        owner = service.open_session(server)
        self.addCleanup(service.close_session, owner)
        library_id = service.tool(owner, "bind_library", {})["library_id"]
        service.tool(owner, "create_concept", {"concept_ip": "A", "name": "A", "understanding": "topic"})
        service.tool(owner, "create_entry", {"entry_ip": "A-1", **ENTRY, "belief": "saved"})
        snapshot = service.admin("admin_snapshot", {"library_id": library_id})["snapshot_path"]
        service.tool(owner, "update_entry", {"entry_ip": "A-1", "belief": "latest"})

        first_reading, release_first, restore_queued = Event(), Event(), Event()
        restoring, release_restore, last_queued, last_reading = Event(), Event(), Event(), Event()
        role = local()
        real_query = LibraryEngine.query_entry
        real_restore = store.restore_library_db
        real_gate = service._gate

        def query(engine, entry_ip):
            if role.name == "first":
                first_reading.set()
                if not release_first.wait(TIMEOUT):
                    raise AssertionError("In-flight reader was not released")
            else:
                last_reading.set()
            return real_query(engine, entry_ip)

        def restore(*args):
            restoring.set()
            if not release_restore.wait(TIMEOUT):
                raise AssertionError("Restore was not released")
            return real_restore(*args)

        @contextmanager
        def observe_gate(target):
            gate = real_gate(target)
            if role.name == "restore":
                self.assertTrue(gate.locked(), "Restore bypassed the in-flight reader")
                restore_queued.set()
            elif role.name == "last":
                self.assertTrue(gate.locked(), "New read bypassed the restore gate")
                last_queued.set()
            with gate:
                yield

        def read(which):
            role.name = which
            return service.tool(owner, "query_entry", {"entry_ip": "A-1"})

        def admin_restore():
            role.name = "restore"
            return service.admin("admin_restore", {"library_id": library_id, "snapshot_path": snapshot})

        with (patch.object(service, "_gate", side_effect=observe_gate),
              patch.object(store, "restore_library_db", side_effect=restore),
              patch.object(LibraryEngine, "query_entry", query),
              ThreadPoolExecutor(max_workers=3) as executor):
            try:
                first = executor.submit(read, "first")
                self.assertTrue(first_reading.wait(TIMEOUT))
                restoration = executor.submit(admin_restore)
                self.assertTrue(restore_queued.wait(TIMEOUT))
                self.assertFalse(restoring.is_set())
                release_first.set()
                self.assertEqual(first.result(timeout=TIMEOUT)["belief"], "latest")
                self.assertTrue(restoring.wait(TIMEOUT))
                last = executor.submit(read, "last")
                self.assertTrue(last_queued.wait(TIMEOUT))
                self.assertFalse(last_reading.is_set())
                release_restore.set()
                self.assertEqual(restoration.result(timeout=TIMEOUT)["library_id"], library_id)
                self.assertEqual(last.result(timeout=TIMEOUT)["belief"], "saved")
            finally:
                release_first.set()
                release_restore.set()
