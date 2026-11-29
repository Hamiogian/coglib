"""Shared fixtures for the coglib v2.0.0 acceptance suite."""

from contextlib import closing
import json
import os
from pathlib import Path
import selectors
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from coglib import daemon, store
from coglib.engine import LibraryEngine
from coglib.errors import CoglibError


ROOT = Path(__file__).resolve().parents[1]
ADMIN = ROOT / "coglib" / "bin" / "coglib-admin"
MCP = ROOT / "coglib" / "bin" / "coglib-mcp"
TIMEOUT = 3
PROCESS_TIMEOUT = 5
CONTRACT = json.loads((ROOT / "docs" / "contract.json").read_text(encoding="utf-8"))
EMPTY_BOARDS = {"goal": None, "focus": [], "diary": {"text": "", "size_bytes": 0, "trigger_bytes": 21504,
                                       "limit_bytes": 28672, "fallback_bytes": 7168}}
ENTRY = {
    "belief": "original belief",
    "confidence": "medium",
    "explanation": "original explanation",
    "evidence_chain": "original evidence",
}


def db_rows(path, sql, parameters=()):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=TIMEOUT)) as db:
        return db.execute(sql, parameters).fetchall()


def downgrade_to_v2(db, version="2.0.0"):
    for table in ("diary_log", "diary_page_changes", "diary_pages", "goal", "focus", "cursors"):
        db.execute(f"DROP TABLE {table}")
    db.execute("DELETE FROM meta WHERE key IN ('diary_revision', 'focus_revision')")
    db.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (version,))


def downgrade_to_v1(path, version="1.0.1"):
    """Rewrite a v2 library file into the exact v1 layout, as older releases created it."""
    with closing(sqlite3.connect(path)) as db, db:
        downgrade_to_v2(db)
        db.execute("DROP TABLE concept_relations")
        db.execute("ALTER TABLE families DROP COLUMN name")
        for new, old in (("high", "高"), ("medium", "中"), ("low", "低")):
            db.execute("UPDATE entries SET confidence = ? WHERE confidence = ?", (old, new))
        db.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (version,))


class IsolatedTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="coglib-test-", dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.temp = Path(directory.name)
        self.workspace = self.temp / "workspace"
        self.workspace.mkdir()

    def assert_error_payload(self, code, payload):
        self.assertEqual(set(payload), {"code", "message", "details"})
        self.assertEqual(payload["code"], code, payload)
        self.assertIsInstance(payload["details"], dict)
        self.assertEqual(payload["message"], CONTRACT["error_contract"]["codes"][code].format(**payload["details"]))
        if code == "CONCEPT_FULL":
            self.assertIn(payload["details"]["concept_ip"], payload["message"])

    def assert_error(self, code, operation, *args, **kwargs):
        with self.assertRaises(CoglibError) as caught:
            operation(*args, **kwargs)
        payload = caught.exception.to_payload()
        self.assert_error_payload(code, payload)
        return payload["details"]

    def until(self, condition, description):
        deadline = time.monotonic() + TIMEOUT
        while True:
            result = condition()
            if result:
                return result
            if time.monotonic() >= deadline:
                self.fail(f"Timed out waiting for {description}")
            time.sleep(0.01)


class EngineTestCase(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.path = self.workspace / "library.db"
        store.init_library_db(self.path, "L-ACCEPTANCE", "Acceptance")
        self.engine = LibraryEngine(self.path, "L-ACCEPTANCE")

    def concept(self, concept_ip, understanding=None, name=None):
        return self.engine.manage_concept(
            "create", concept_ip=concept_ip, name=name or concept_ip, understanding=understanding or f"topic {concept_ip}",
        )

    def create(self, entry_ip, **fields):
        return self.engine.write_entry("create", entry_ip, **(ENTRY | fields))

    def state(self):
        with store.transaction(self.path) as db:
            return store.metadata(db), dict(db.execute("SELECT family_ip, last_used_seq FROM families"))

    def persisted_state(self):
        # Include identifiers, prose, references, reviews, receipts and history in atomicity checks.
        with store.transaction(self.path) as db:
            return tuple(db.iterdump())


class MCPProcess:
    """Drive the public stdio executable with bounded, unbuffered reads."""

    def __init__(self, process, framed):
        self.process = process
        self.framed = framed
        self.buffer = bytearray()
        self.request_id = 0

    def read_response(self):
        deadline = time.monotonic() + TIMEOUT
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)

            def read_more():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise AssertionError(f"MCP response timed out, buffered bytes: {self.buffer!r}")
                data = os.read(self.process.stdout.fileno(), 65536)
                if not data:
                    raise AssertionError(f"MCP exited before a complete response: {self.buffer!r}")
                self.buffer.extend(data)

            separator = b"\r\n\r\n" if self.framed else b"\n"
            while separator not in self.buffer:
                read_more()
            end = self.buffer.index(separator)
            header = bytes(self.buffer[:end])
            del self.buffer[:end + len(separator)]
            if not self.framed:
                return json.loads(header)
            name, length = header.split(b":", 1)
            if name.lower() != b"content-length":
                raise AssertionError(f"Unexpected response framing: {header!r}")
            length = int(length)
            while len(self.buffer) < length:
                read_more()
            body = bytes(self.buffer[:length])
            del self.buffer[:length]
            return json.loads(body)

    def send(self, method, params=None, *, notification=False):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notification:
            self.request_id += 1
            message["id"] = self.request_id
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        if self.framed:
            wire = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        else:
            wire = body + b"\n"
        self.process.stdin.write(wire)
        self.process.stdin.flush()
        return message.get("id")

    def call(self, method, params=None):
        request_id = self.send(method, params)
        envelope = self.read_response()
        if envelope.get("jsonrpc") != "2.0" or envelope.get("id") != request_id or "result" not in envelope:
            raise AssertionError(f"Unexpected MCP response: {envelope!r}")
        return envelope["result"]

    def tool(self, name, arguments):
        return self.call("tools/call", {"name": name, "arguments": arguments})


class DaemonTestCase(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.runtime = self.temp / "run"
        self.runtime.mkdir(mode=0o700)
        environment = patch.dict(os.environ, {
            "XDG_RUNTIME_DIR": str(self.runtime),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.socket_path = daemon._runtime_path(self.workspace) / "daemon.sock"
        self.admin_socket_path = self.socket_path.with_name("admin.sock")
        self.fallback = daemon._fallback_dir(daemon._workspace_hash(self.workspace))
        self.addCleanup(shutil.rmtree, self.fallback, ignore_errors=True)
        self.addCleanup(self.stop_workspace)
        self.registry_path = self.workspace / ".coglib" / "registry.db"
        self.pointer_path = self.registry_path.with_name("runtime.json")
        self.snapshots = self.registry_path.parent / "snapshots"

    def stop_workspace(self):
        # Use the public command even in tests that also exercise shutdown mid-test.
        result = self.admin("stop-daemon")
        self.assertIn(result["status"], ("stopped", "not_running"))
        self.assertFalse(self.socket_path.exists())
        self.assertFalse(self.admin_socket_path.exists())
        self.assertFalse((self.fallback / "daemon.sock").exists())
        self.assertFalse((self.fallback / "admin.sock").exists())
        self.assertFalse(self.pointer_path.exists())

    def start(self):
        return daemon.ensure_daemon_running(self.workspace, timeout=TIMEOUT)

    def client(self, *, session=True):
        client = daemon.DaemonClient(self.start(), timeout=TIMEOUT)
        self.addCleanup(client.close)
        if session:
            client.hello()
        return client

    def library(self, owner=None, **args):
        if owner is None:
            owner = self.client()
        result = owner.call_tool("bind_library", args)
        self.assertEqual(result["status"], "bound")
        return owner, result["library_id"]

    def library_path(self, library_id):
        return self.registry_path.parent / "libraries" / f"{library_id}.db"

    def rpc(self, method, **params):
        with daemon.DaemonClient(self.admin_socket_path, timeout=TIMEOUT) as client:
            return client.request(method, **params)

    def admin(self, *args, code=None):
        result = subprocess.run(
            [str(ADMIN), "--workspace", str(self.workspace), "--json", *map(str, args)],
            cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, timeout=PROCESS_TIMEOUT,
        )
        self.assertEqual(result.returncode, 0 if code is None else 1, (result.stdout, result.stderr))
        payload = json.loads(result.stdout)
        if code is not None:
            self.assert_error_payload(code, payload)
        return payload

    @staticmethod
    def finish_process(process):
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=PROCESS_TIMEOUT)

    def spawn(self, command, **kwargs):
        process = subprocess.Popen(command, cwd=ROOT, **kwargs)
        self.addCleanup(self.finish_process, process)
        return process

    def mcp(self, *, framed=False, result_channel="both", part_bytes=None):
        # Most assertions inspect structuredContent; the default text channel has its own test.
        channel = [] if result_channel is None else ["--result-channel", result_channel]
        size = [] if part_bytes is None else ["--part-bytes", str(part_bytes)]
        process = self.spawn(
            [str(MCP), "--workspace", str(self.workspace), *channel, *size],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        return MCPProcess(process, framed)

    def seed(self, client, concept_ip="A", *, entry_ip=None, **fields):
        client.call_tool("create_concept", {
            "concept_ip": concept_ip, "name": concept_ip, "understanding": f"topic {concept_ip}",
        })
        if entry_ip is None:
            entry_ip = f"{concept_ip}-1"
        return client.call_tool("create_entry", {
            "entry_ip": entry_ip, **(ENTRY | fields),
        })
