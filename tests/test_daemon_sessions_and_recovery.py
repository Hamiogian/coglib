"""Acceptance §VIII.1, §VIII.2, and §VIII.7: daemon lifecycle and durable ownership."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
from select import select
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
from threading import Event, current_thread
from unittest.mock import patch

from coglib import daemon, store
from coglib.engine import LibraryEngine
from coglib.registry import Registry
from tests import (
    CONTRACT, EMPTY_BOARDS, ENTRY, DaemonTestCase, IsolatedTestCase, TIMEOUT, db_rows,
)


class StartupTests(DaemonTestCase):
    def test_concurrent_alias_autostart_uses_one_canonical_daemon_and_flock(self):
        aliases = [self.temp / "alias-one", self.temp / "alias-two"]
        for alias in aliases:
            alias.symlink_to(self.workspace, target_is_directory=True)
        script = """
import json
from pathlib import Path
import sys
from coglib.daemon import daemon_health, ensure_daemon_running
print("ready", flush=True)
sys.stdin.buffer.read(1)
workspace = Path(sys.argv[1])
path = ensure_daemon_running(workspace, timeout=3)
print(json.dumps(daemon_health(workspace, path)))
"""
        # Hold the startup lock until both independent launcher processes are ready.
        directory = daemon.runtime_dir(self.workspace)
        with daemon._lock_file(directory / "startup.lock") as startup_lock:
            fcntl.flock(startup_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            workers = [
                self.spawn([sys.executable, "-c", script, str(alias)], stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                for alias in aliases
            ]
            for child in workers:
                self.assertTrue(select([child.stdout], [], [], TIMEOUT)[0], "Launcher never reached the barrier")
                self.assertEqual(child.stdout.readline(), b"ready\n")
            for child in workers:
                child.stdin.write(b"x")
                child.stdin.flush()

        reports = []
        for child in workers:
            out, err = child.communicate(timeout=TIMEOUT)
            self.assertEqual(child.returncode, 0, err)
            reports.append(json.loads(out))
        health = reports[0]
        self.assertEqual(reports, [health, health])
        self.assertEqual(health["workspace"], str(self.workspace.resolve()))
        self.assertEqual(health["socket"], str(self.socket_path))
        self.assertEqual(json.loads(self.pointer_path.read_text()), health)
        self.assertEqual(stat.S_IMODE(self.socket_path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        for lock_path in (directory / "daemon.lock", self.fallback / "daemon.lock"):
            with lock_path.open("rb") as held:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_stale_socket_can_only_be_replaced_by_the_daemon_lock_holder(self):
        directory = daemon.runtime_dir(self.workspace)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(str(self.socket_path))
        previous = self.socket_path.stat()
        self.assertIsNone(daemon.daemon_health(self.workspace, self.socket_path))
        with daemon._lock_file(directory / "daemon.lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            contender = subprocess.run(
                [sys.executable, "-m", "coglib.daemon", "--workspace", str(self.workspace)],
                capture_output=True, timeout=TIMEOUT,
            )
            self.assertEqual(contender.returncode, 0, contender.stderr)
            self.assertEqual(self.socket_path.stat(), previous)
            self.assertFalse(self.pointer_path.exists())
        self.assertEqual(self.start(), self.socket_path)
        self.assertIsNotNone(daemon.daemon_health(self.workspace, self.socket_path))
        self.assertEqual(self.admin("stop-daemon")["status"], "stopped")
        self.assertFalse(self.socket_path.exists())
        self.assertFalse(self.pointer_path.exists())

    def test_mcp_stdio_reaches_eof_within_three_seconds_while_detached_daemon_lives(self):
        frontend = self.mcp()
        result = frontend.tool("bind_library", {"name": "detached"})
        self.assertFalse(result["isError"], result)
        health = daemon.daemon_health(self.workspace, self.socket_path)
        out, err = frontend.process.communicate(timeout=TIMEOUT)
        self.assertEqual((frontend.process.returncode, out, err), (0, b"", b""))
        self.assertEqual(daemon.daemon_health(self.workspace, self.socket_path), health)
        self.assertEqual(os.getsid(health["pid"]), health["pid"])
        self.assertNotEqual(health["pid"], frontend.process.pid)
        self.assertTrue(self.rpc("admin_status")["running"])

    def test_wsl_workspace_runtime_paths_use_native_xdg_or_tmp(self):
        # Model a DrvFS workspace path without requiring or changing a host mount.
        drvfs_workspace = Path("/mnt/c") / self.temp.name / "workspace"
        with patch.object(Path, "stat", return_value=self.workspace.stat()) as stat_workspace:
            digest = daemon._workspace_hash(drvfs_workspace)
            stat_workspace.assert_called_once_with()
        self.assertEqual(daemon._runtime_path(self.workspace), self.runtime / "coglib" / digest)
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.temp / "missing")}):
            self.assertEqual(daemon._runtime_path(self.workspace), Path("/tmp") / f"coglib-{os.getuid()}" / digest)
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}):
            fallback_socket = self.start()
            self.assertEqual(fallback_socket, self.fallback / "daemon.sock")
            self.assertTrue(fallback_socket.is_socket())
        self.assertEqual(json.loads(self.pointer_path.read_text())["socket"], str(fallback_socket))
        # A CLI using a different XDG directory still finds the daemon via its pointer.
        self.assertTrue(self.admin("status")["running"])
        self.assertEqual(self.start(), fallback_socket)

    def test_distinct_realpaths_with_same_filesystem_identity_share_daemon_and_pointer(self):
        alias = self.workspace.with_name("Workspace")
        alias.mkdir()
        self.assertNotEqual(alias.resolve(), self.workspace.resolve())
        info = self.workspace.stat()
        with patch.dict(os.environ, {"XDG_RUNTIME_DIR": ""}):
            socket_path = self.start()
        (alias / ".coglib").symlink_to(self.pointer_path.parent, target_is_directory=True)
        real_stat = Path.stat

        def case_insensitive_stat(path, *args, **kwargs):
            return info if path == alias else real_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", case_insensitive_stat):
            self.assertEqual(daemon._runtime_path(alias), daemon._runtime_path(self.workspace))
            self.assertEqual(daemon.ensure_daemon_running(alias), socket_path)
            self.assertEqual(daemon.ensure_daemon_running(alias, admin=True), socket_path.with_name("admin.sock"))
            health = daemon.daemon_health(alias, socket_path)
            self.assertEqual(health, json.loads(self.pointer_path.read_text()))
            self.assertEqual(health["workspace_fs_id"], f"{info.st_dev}:{info.st_ino}")
            self.assertEqual(health["workspace"], str(self.workspace))
        self.assertIsNone(daemon.daemon_health(alias, socket_path))

    def test_admin_socket_has_separate_rpc_methods_and_is_removed_at_shutdown(self):
        self.start()
        pointer = json.loads(self.pointer_path.read_text())
        self.assertEqual(pointer["socket"], str(self.socket_path))
        self.assertEqual(pointer["admin_socket"], str(self.admin_socket_path))
        self.assertEqual(stat.S_IMODE(self.admin_socket_path.stat().st_mode), 0o600)
        with daemon.DaemonClient(self.socket_path, TIMEOUT) as mcp:
            self.assert_error("INVALID_ARGUMENT", mcp.request, "admin_status")
        with daemon.DaemonClient(self.socket_path, TIMEOUT) as mcp:
            self.assertTrue(mcp.hello())
            self.assert_error("INVALID_ARGUMENT", mcp.request, "admin_stop_daemon")
            self.assertEqual(mcp.call_tool("list_libraries", {}), {"libraries": []})
        self.assert_error("INVALID_ARGUMENT", self.rpc, "hello")
        self.assert_error("INVALID_ARGUMENT", self.rpc, "tool_call", name="list_libraries", arguments={})
        self.assertEqual(self.rpc("ping"), pointer)
        self.assertTrue(self.admin("status")["running"])
        self.assertEqual(self.admin("stop-daemon")["status"], "stopped")
        self.assertFalse(self.socket_path.exists())
        self.assertFalse(self.admin_socket_path.exists())

    def test_daemon_startup_recovers_active_library_with_hot_delete_journal(self):
        registry = Registry(self.workspace)
        library_id = registry.create_library("S-offline")["library_id"]
        path = registry.library_path(library_id)
        LibraryEngine(path, library_id).manage_concept("create", concept_ip="A", name="A", understanding="committed")
        script = """
import os
import sqlite3
import sys

db = sqlite3.connect(sys.argv[1], isolation_level=None)
assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
db.execute("CREATE TABLE spill(value)")
db.executemany("INSERT INTO spill VALUES (zeroblob(4000))", [()] * 24)
db.execute("PRAGMA cache_size=1")
db.execute("PRAGMA cache_spill=ON")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE families SET topic_description = 'uncommitted'")
db.execute("UPDATE spill SET value = replace(hex(value), '0', '1')")
os._exit(0)
"""
        subprocess.run([sys.executable, "-c", script, str(path)], check=True, timeout=TIMEOUT)
        journal = path.with_name(path.name + "-journal")
        self.assertEqual(journal.read_bytes()[:8], bytes.fromhex("d9d505f920a163d7"))
        with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
            db_rows(path, "SELECT topic_description FROM families")

        self.start()
        self.assertFalse(journal.exists())
        self.assertEqual(self.admin("inspect", library_id)["concepts"][0]["understanding"], "committed")
        snapshot = self.admin("snapshot", library_id)["snapshot_path"]
        self.assertEqual(db_rows(Path(snapshot), "SELECT topic_description FROM families"), [("committed",)])

    def test_sigkill_restart_reconciles_partial_and_unpublished_creation_and_deleting_tombstone(self):
        process = self.spawn(
            [sys.executable, "-m", "coglib.daemon", "--workspace", str(self.workspace)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.until(lambda: daemon.daemon_health(self.workspace, self.socket_path), "foreground daemon startup")
        original, live_id = self.library(name="durable")
        self.seed(original, belief="durable belief")
        incumbent = self.client()
        approved = incumbent.call_tool("bind_library", {"library_id": live_id})
        self.rpc("admin_approve_request", request_id=approved["request_id"])
        requester = self.client()
        pending = requester.call_tool("bind_library", {"library_id": live_id})
        _, doomed_id = self.library(name="doomed")

        process.kill()
        out, err = process.communicate(timeout=TIMEOUT)
        self.assertEqual(process.returncode, -signal.SIGKILL, (out, err))
        self.assertTrue(self.socket_path.is_socket())
        self.assertIsNone(daemon.daemon_health(self.workspace, self.socket_path))
        registry = Registry(self.workspace)
        binding = registry.get_library(live_id)
        self.assertEqual((binding["bound_session_id"], binding["binding_generation"]), (incumbent.session_id, 2))
        self.assertEqual(registry.get_request(pending["request_id"])["status"], "pending")

        orphan = registry.library_path("L-UNPUBLISHED")
        store.init_library_db(orphan, "L-UNPUBLISHED", "unpublished")
        partial = registry.library_path("L-PARTIAL")
        partial.write_bytes(b"interrupted SQLite initialization")
        sidecars = [orphan.with_name(orphan.name + "-wal"), partial.with_name(partial.name + "-shm")]
        for path in sidecars:
            path.touch()
        self.assertEqual(registry.begin_delete_library(doomed_id)["status"], "deleting")
        doomed = registry.library_path(doomed_id)
        self.assertTrue(doomed.exists())
        self.assertEqual(db_rows(registry.db_path, "SELECT status FROM libraries WHERE library_id = ?", (doomed_id,)),
                         [("deleting",)])
        self.assertEqual([row["library_id"] for row in registry.list_libraries()], [live_id])

        self.start()
        for path in (orphan, partial, doomed, *sidecars):
            self.assertFalse(path.exists(), str(path))
        self.assertEqual(db_rows(registry.db_path, "SELECT status FROM libraries WHERE library_id = ?", (doomed_id,)), [])
        self.assertEqual(db_rows(registry.db_path, "SELECT action FROM registry_audit WHERE action = 'delete_library'"),
                         [("delete_library",)])
        self.assertEqual(registry.get_library(live_id), binding)
        request = registry.get_request(pending["request_id"])
        self.assertEqual(request["status"], "expired")
        self.assertIsNotNone(request["resolved_at"])
        self.assert_error("APPROVAL_EXPIRED", self.rpc, "admin_approve_request", request_id=pending["request_id"])

        new = self.client()
        row, = new.call_tool("list_libraries", {})["libraries"]
        self.assertEqual((row["library_id"], row["binding_status"], row["session_liveness"]),
                         (live_id, "bound", "offline"))
        new_request = new.call_tool("bind_library", {"library_id": live_id})
        self.assertEqual(new_request["status"], "pending_approval")
        self.assert_error("BINDING_REQUIRED", new.call_tool, "view_index", {})
        self.assert_error("BINDING_REQUIRED", new.call_tool, "list_reviews", {})
        self.rpc("admin_approve_request", request_id=new_request["request_id"])
        self.assertEqual(registry.get_library(live_id)["binding_generation"], 3)
        self.assertEqual(new.call_tool("query_entry", {"entry_ip": "A-1"})["belief"], "durable belief")


class PeerCredentialTests(IsolatedTestCase):
    def test_client_checks_peer_credentials_before_sending_any_rpc(self):
        path = self.temp / "test.sock"
        uid = os.getuid()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen()
            listener.settimeout(TIMEOUT)
            with daemon.DaemonClient(path, TIMEOUT) as client, patch.object(daemon.os, "getuid", return_value=uid + 1):
                details = self.assert_error("STORAGE_ERROR", client.request, "ping")
            self.assertIn("peer UID", details["reason"])
            connection, _ = listener.accept()
            with connection:
                connection.settimeout(TIMEOUT)
                self.assertEqual(connection.recv(1), b"")

    def test_server_rejects_mismatched_peer_before_dispatch(self):
        path = self.temp / "test.sock"
        service = daemon.WorkspaceDaemon(Registry(self.workspace), path, Event())
        with daemon._UnixServer(service, str(path), admin_only=True) as server:
            server.server_bind()
            server.server_activate()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(TIMEOUT)
                client.connect(str(path))
                with (patch.object(daemon.os, "getuid", return_value=os.getuid() + 1),
                      patch.object(service, "admin") as dispatch):
                    server.handle_request()
                    self.assertEqual(client.recv(1), b"")
                    dispatch.assert_not_called()

    def test_client_does_not_trust_group_writable_fallback(self):
        directory = self.temp / "coglib-fallback" / "workspace"
        directory.mkdir(parents=True, mode=0o700)
        directory.parent.chmod(0o770)
        path = directory / "daemon.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen()
            with daemon.DaemonClient(path, 0.1) as client, patch.object(daemon, "_fallback_dir", return_value=directory):
                details = self.assert_error("STORAGE_ERROR", client.request, "ping")
            self.assertIn("unsafe runtime directory", details["reason"])
            self.assertFalse(select([listener], [], [], 0)[0])


class JournalingTests(IsolatedTestCase):
    def test_open_db_probes_wal_with_synchronous_full(self):
        path = self.workspace / "wal.db"
        with patch.object(store, "_probe_wal_writer", wraps=store._probe_wal_writer) as probe:
            with closing(store.open_db(path)) as db:
                probe.assert_called_once_with(db)
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)
                db.execute("CREATE TABLE test(value)")
                db.execute("INSERT INTO test VALUES ('durable')")
        self.assertEqual(db_rows(path, "SELECT value FROM test"), [("durable",)])

    def test_wal_shared_memory_failure_safely_reopens_in_delete_mode(self):
        path = self.workspace / "fallback.db"
        store.init_library_db(path, "L-FALLBACK", None)
        engine = LibraryEngine(path, "L-FALLBACK")
        engine.manage_concept("create", concept_ip="A", name="A", understanding="preserved")
        failure = sqlite3.OperationalError("simulated shared memory I/O failure")
        failure.sqlite_errorcode = sqlite3.SQLITE_IOERR_SHMMAP
        with patch.object(store, "_probe_wal_writer", side_effect=failure) as probe:
            with closing(store.open_db(path)) as db:
                probe.assert_called_once()
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                self.assertEqual(db.execute("PRAGMA synchronous").fetchone()[0], 2)
                self.assertEqual(db.execute("PRAGMA locking_mode").fetchone()[0], "normal")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("UPDATE families SET topic_description = 'committed'")
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            self.assertEqual(db.execute("PRAGMA quick_check").fetchone()[0], "ok")
        self.assertFalse(path.with_name(path.name + "-wal").exists())
        self.assertFalse(path.with_name(path.name + "-shm").exists())
        self.assertEqual(engine.query_concept("A")["understanding"], "committed")


class SessionTests(DaemonTestCase):
    def test_logical_session_resumes_after_disconnect_and_daemon_restart(self):
        session_id = "agy:4ec663dc-a188-48dd-a7cb-b3defe23750b"
        owner = self.client(session=False)
        binding = owner.call_tool("bind_library", {"name": "logical owner"}, session_id=session_id)
        self.assertEqual(binding["status"], "bound")
        self.assertEqual(owner.session_id, session_id)
        target = {"library_id": binding["library_id"]}
        self.seed(owner)
        original_index = owner.call_tool("view_index", {})
        owner.close()

        with self.client(session=False) as reconnected:
            self.assertEqual(reconnected.hello(session_id), session_id)
            self.assertEqual(reconnected.call_tool("view_index", {}), original_index)
            self.assertEqual(reconnected.call_tool("bind_library", target), binding)

        self.stop_workspace()
        reconnected = self.client(session=False)
        self.assertEqual(reconnected.call_tool("view_index", {}, session_id=session_id), original_index)
        self.assertEqual(reconnected.call_tool("bind_library", target), binding)
        self.assertEqual(self.rpc("admin_requests"), {"requests": []})

        successor = self.client(session=False)
        pending = successor.call_tool("bind_library", target, session_id="agy:a-different-conversation")
        self.assertEqual(pending["status"], "pending_approval")
        self.assert_error("BINDING_REQUIRED", successor.call_tool, "view_index", {})
        self.assertEqual(self.rpc("admin_approve_request", request_id=pending["request_id"]), binding)
        self.assertEqual(successor.call_tool("view_index", {}), original_index)
        self.assertEqual(self.assert_error("SESSION_REBOUND", reconnected.call_tool, "view_index", {}), target)

    def test_hello_rejects_invalid_logical_ids_and_unknown_params(self):
        for session_id in ("S-1234", "", "   ", "agy:", "missing-prefix", "agy:id\n", "agy:" + "a" * 96, 123):
            with self.subTest(session_id=session_id), self.client(session=False) as client:
                details = self.assert_error("INVALID_ARGUMENT", client.hello, session_id)
                self.assertEqual(details, {"field": "session_id", "reason": "invalid logical session_id"})
                self.assertIsNone(client.session_id)
        with self.client(session=False) as client:
            self.assert_error("INVALID_ARGUMENT", client.request, "hello", session_id="agy:valid", unknown=True)
        self.assertRegex(self.client().session_id, r"^S-[a-f0-9]{16}$")

    def test_duplicate_subject_names_are_sorted_advisories_for_creation_and_rename(self):
        shared = "共享主体"
        warning = CONTRACT["duplicate_name_warning"]
        first, second, third = (self.client() for _ in range(3))
        args = {"name": shared, "request_id": "create-first"}
        initial = first.call_tool("bind_library", args)
        first_id = initial["library_id"]
        self.assertEqual(initial, {"status": "bound", "library_id": first_id, "library_name": shared})
        duplicate = second.call_tool("bind_library", {"name": shared, "request_id": "create-second"})
        second_id = duplicate["library_id"]
        self.assertEqual(duplicate, {
            "status": "bound", "library_id": second_id, "library_name": shared,
            "duplicate_name_library_ids": [first_id], "duplicate_name_warning": warning,
        })
        self.assertEqual(second.call_tool("bind_library", {"name": shared, "request_id": "create-second"}),
                         duplicate)
        _, third_id = self.library(third, name="其他主体")
        initial_duplicates = sorted((first_id, second_id))
        rename = {"name": shared, "request_id": "rename-third"}
        renamed = third.call_tool("rename_library", rename)
        self.assertEqual(renamed, {
            "status": "renamed", "library_id": third_id, "previous_name": "其他主体", "library_name": shared,
            "duplicate_name_library_ids": initial_duplicates, "duplicate_name_warning": warning,
        })
        self.admin("delete-library", second_id, "--confirm-library-id", second_id)
        self.assertEqual(third.call_tool("rename_library", rename), renamed)
        self.assertEqual(third.call_tool("rename_library", {"name": shared})["duplicate_name_library_ids"],
                         [first_id])

    def test_bind_validation_discovery_same_library_and_single_library_constraint(self):
        owner = self.client()
        self.assert_error("BINDING_REQUIRED", owner.call_tool, "view_index", {})
        for args in ({"library_id": ""}, {"name": "one", "reason": "stray"}, {"name": "  "},
                     {"library_id": "L-MISSING", "name": "stray"}):
            with self.subTest(args=args):
                self.assert_error("INVALID_ARGUMENT", owner.call_tool, "bind_library", args)
        self.assert_error("LIBRARY_NOT_FOUND", owner.call_tool, "bind_library", {"library_id": "L-MISSING"})

        args = {"name": "中文 owner", "request_id": "same-id"}
        owner, library_id = self.library(owner, **args)
        self.seed(owner)
        owner.call_tool("create_entry", {"entry_ip": "A-2", **ENTRY, "belief": "@A-1"})
        owner.call_tool("update_entry", {"entry_ip": "A-1", "belief": "changed",
                                       "request_id": "same-id"})
        other, other_id = self.library(name="second")
        catalog = owner.call_tool("list_libraries", {"query": "中文"})
        item, = catalog["libraries"]
        self.assertEqual(set(item), {"library_id", "library_name", "created_at", "binding_status", "session_liveness"})
        self.assertEqual(item | {"created_at": None}, {
            "library_id": library_id, "library_name": args["name"], "binding_status": "bound",
            "session_liveness": "online", "created_at": None,
        })
        self.assertTrue(item["created_at"])
        self.assertEqual(owner.call_tool("list_libraries", {"query": library_id}), catalog)
        registry = Registry(self.workspace)
        binding = registry.get_library(library_id)
        engine = LibraryEngine(self.library_path(library_id), library_id)
        content_before, audit_before = engine.admin_inspect(), engine.admin_log()
        registry_audit = db_rows(self.registry_path, "SELECT * FROM registry_audit")
        same = owner.call_tool("bind_library", {"library_id": library_id})
        self.assertEqual(same, {"status": "bound", "library_id": library_id, "library_name": args["name"]})
        self.assertEqual(owner.call_tool("bind_library", args), same | {
            "pending_reviews_reminder": [{"entry_ip": "A-2", "target_ip": "A-1", "fields": ["belief"],
                                          "event": "updated", "level": "grey"}],
        })
        self.assertEqual(owner.call_tool("coglib_guide", {})["initialize_instructions"], CONTRACT["initialize_instructions"])
        self.assert_error("SESSION_ALREADY_BOUND", owner.call_tool, "bind_library", {})
        self.assert_error("SESSION_ALREADY_BOUND", owner.call_tool, "bind_library", {"library_id": other_id})
        self.assert_error("IDEMPOTENCY_CONFLICT", owner.call_tool, "bind_library", args | {"name": "changed"})
        self.assertEqual(registry.get_library(library_id), binding)
        self.assertEqual(db_rows(self.registry_path, "SELECT * FROM registry_audit"), registry_audit)
        self.assertEqual(engine.admin_inspect(), content_before)
        self.assertEqual(engine.admin_log(), audit_before)
        self.assertEqual(other.call_tool("view_index", {}),
                         {**EMPTY_BOARDS, "library_id": other_id, "library_name": "second", "concepts": [], "pending_reviews": []})

    def test_offline_owner_still_requires_approval_and_denial_preserves_owner(self):
        owner, library_id = self.library(name="offline owner")
        self.seed(owner)
        registry = Registry(self.workspace)
        binding = registry.get_library(library_id)
        owner.close()
        newcomer = self.client()
        self.until(lambda: newcomer.call_tool("list_libraries", {})["libraries"][0]["session_liveness"] == "offline",
                   "old session EOF")
        args = {"library_id": library_id, "reason": "resume"}
        pending = newcomer.call_tool("bind_library", args)
        self.assertEqual(pending, {
            "status": "pending_approval", "library_id": library_id, "library_name": "offline owner",
            "request_id": pending["request_id"], "message": CONTRACT["rebind_pending_example"]["message"],
        })
        self.assertEqual(newcomer.call_tool("bind_library", args), pending)
        self.assertEqual(newcomer.call_tool("bind_library", args | {"request_id": pending["request_id"]}), pending)
        self.assertEqual(len(self.rpc("admin_requests")["requests"]), 1)
        self.assert_error("BINDING_REQUIRED", newcomer.call_tool, "query_entry", {"entry_ip": "A-1"})
        denied = self.rpc("admin_deny_request", request_id=pending["request_id"])
        self.assertEqual(denied["status"], "denied")
        self.assert_error("BIND_APPROVAL_DENIED", newcomer.call_tool, "bind_library",
                          args | {"request_id": pending["request_id"]})
        self.assertEqual(registry.get_library(library_id), binding)
        renewal = newcomer.call_tool("bind_library", args)
        self.assertNotEqual(renewal["request_id"], pending["request_id"])
        result = self.rpc("admin_approve_request", request_id=renewal["request_id"])
        self.assertEqual(result, newcomer.call_tool("bind_library", args | {"request_id": renewal["request_id"]}))
        self.assertEqual(newcomer.call_tool("query_entry", {"entry_ip": "A-1"})["belief"], "original belief")
        updated = registry.get_library(library_id)
        self.assertEqual(updated["bound_session_id"], newcomer.session_id)
        self.assertEqual(updated["binding_generation"], binding["binding_generation"] + 1)

    def test_requesting_another_library_then_creating_supersedes_only_own_pending_request(self):
        _, first = self.library(name="first")
        _, second = self.library(name="second")
        requester, bystander = self.client(), self.client()
        first_id = requester.call_tool("bind_library", {"library_id": first})["request_id"]
        independent = bystander.call_tool("bind_library", {"library_id": first})["request_id"]
        second_id = requester.call_tool("bind_library", {"library_id": second})["request_id"]
        self.assert_error("APPROVAL_EXPIRED", requester.call_tool, "bind_library",
                          {"library_id": first, "request_id": first_id})
        self.assertCountEqual([row["request_id"] for row in self.rpc("admin_requests")["requests"]],
                              [second_id, independent])
        self.library(requester, name="newly created")
        self.assert_error("APPROVAL_EXPIRED", requester.call_tool, "bind_library",
                          {"library_id": second, "request_id": second_id})
        self.assert_error("APPROVAL_EXPIRED", self.rpc, "admin_approve_request", request_id=second_id)
        self.assertEqual([row["request_id"] for row in self.rpc("admin_requests")["requests"]], [independent])

    def test_requester_eof_and_sigkill_expire_requests_and_keep_owner(self):
        _, library_id = self.library(name="owner")
        registry = Registry(self.workspace)
        before = registry.get_library(library_id)
        for exit_mode in ("eof", "sigkill"):
            with self.subTest(exit_mode=exit_mode):
                requester = self.mcp()
                result = requester.tool("bind_library", {"library_id": library_id})
                self.assertFalse(result["isError"], result)
                pending = result["structuredContent"]
                self.assertEqual(pending["status"], "pending_approval")
                request_id = pending["request_id"]
                if exit_mode == "sigkill":
                    requester.process.kill()
                requester.process.communicate(timeout=TIMEOUT)
                self.assertEqual(requester.process.returncode, 0 if exit_mode == "eof" else -signal.SIGKILL)
                self.until(lambda: registry.get_request(request_id)["status"] == "expired",
                           f"request expiry after {exit_mode}")
                self.assert_error("APPROVAL_EXPIRED", self.rpc, "admin_approve_request", request_id=request_id)
                self.assertEqual(registry.get_library(library_id), before)
        self.assertEqual(self.rpc("admin_requests"), {"requests": []})

    def test_generation_mismatch_expires_otherwise_pending_approval(self):
        owner, library_id = self.library()
        requester = self.client()
        pending = requester.call_tool("bind_library", {"library_id": library_id})
        request_id = pending["request_id"]
        registry = Registry(self.workspace)
        original = registry.get_library(library_id)
        with store.transaction(registry.db_path, write=True) as db:
            db.execute("UPDATE libraries SET binding_generation = binding_generation + 1 WHERE library_id = ?",
                       (library_id,))
        self.assertEqual(registry.get_request(request_id)["status"], "pending")
        self.assertEqual(self.rpc("admin_requests"), {"requests": []})
        self.assert_error("APPROVAL_EXPIRED", self.rpc, "admin_approve_request", request_id=request_id)
        self.assert_error("APPROVAL_EXPIRED", requester.call_tool, "bind_library",
                          {"library_id": library_id, "request_id": request_id})
        self.assertEqual(registry.get_request(request_id)["status"], "expired")
        self.assertEqual(registry.get_library(library_id),
                         original | {"binding_generation": original["binding_generation"] + 1})
        self.assertEqual(owner.call_tool("view_index", {})["concepts"], [])

    def test_approved_handoff_revokes_old_tools_and_both_kinds_of_replay(self):
        creation = {"name": "handoff", "request_id": "create-once"}
        old, library_id = self.library(**creation)
        self.seed(old)
        write = {"entry_ip": "A-1", "belief": "saved", "request_id": "write-once"}
        receipt = old.call_tool("update_entry", write)
        new = self.client()
        pending = new.call_tool("bind_library", {"library_id": library_id})
        self.rpc("admin_approve_request", request_id=pending["request_id"])
        for tool, args in (("view_index", {}), ("update_entry", write), ("bind_library", creation)):
            with self.subTest(tool=tool):
                self.assertEqual(self.assert_error("SESSION_REBOUND", old.call_tool, tool, args),
                                 {"library_id": library_id})
        self.assertEqual(new.call_tool("update_entry", write), receipt)
        self.assertEqual(new.call_tool("query_entry", {"entry_ip": "A-1"})["belief"], "saved")

    def test_committed_request_with_discarded_stdio_response_replays_once_after_handoff(self):
        frontend = self.mcp()
        original = frontend.tool("bind_library", {"name": "retry"})
        self.assertFalse(original["isError"], original)
        library_id = original["structuredContent"]["library_id"]
        family = frontend.tool("create_concept", {"concept_ip": "A", "name": "A", "understanding": "retry"})
        self.assertFalse(family["isError"], family)
        write = {"entry_ip": "A-1", **ENTRY, "belief": "committed", "request_id": "lost-response"}
        path = self.library_path(library_id)
        # Send the request, observe the durable commit out of band, and drop the frontend
        # without reading or using the response to that request.
        frontend.send("tools/call", {"name": "create_entry", "arguments": write})
        row, = self.until(lambda: db_rows(path, "SELECT base_receipt_json FROM idempotency_records WHERE request_id = ?",
                                         ("lost-response",)), "write and receipt commit")
        frontend.process.kill()
        frontend.process.wait(timeout=TIMEOUT)
        engine = LibraryEngine(path, library_id)
        before, audit = engine.admin_inspect(), engine.admin_log()
        new = self.client()
        pending = new.call_tool("bind_library", {"library_id": library_id})
        self.rpc("admin_approve_request", request_id=pending["request_id"])
        self.assertEqual(new.call_tool("create_entry", write), json.loads(row[0]))
        self.assertEqual(engine.admin_inspect(), before)
        self.assertEqual(engine.admin_log(), audit)
        self.assertEqual(engine.admin_entry("A-1")["belief"], "committed")


class LogicalSessionLivenessTests(IsolatedTestCase):
    def test_rolling_reconnect_preserves_liveness_and_pending_request(self):
        registry = Registry(self.workspace)
        library_id = registry.create_library("S-offline")["library_id"]
        service = daemon.WorkspaceDaemon(registry, self.temp / "unused.sock", Event())
        session_id = "opencode:ses_123"
        first, first_peer = socket.socketpair()
        second, second_peer = socket.socketpair()
        with first, first_peer, second, second_peer:
            self.assertEqual(service.open_session(first, session_id), session_id)
            target = {"library_id": library_id}
            pending = service.tool(session_id, "bind_library", target)
            self.assertEqual(pending["status"], "pending_approval")
            request_id = pending["request_id"]

            self.assertEqual(service.open_session(second, session_id), session_id)
            first_peer.close()
            self.assertEqual(service._online(), {session_id})
            service.close_session(session_id, first)
            self.assertEqual(service._online(), {session_id})
            self.assertEqual(registry.get_request(request_id)["status"], "pending")
            self.assertEqual(service.tool(session_id, "bind_library", target), pending)

            service.close_session(session_id, second)
            self.assertEqual(service.online_sessions, set())
            self.assertEqual(registry.get_request(request_id)["status"], "expired")


class HandoffSerializationTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.registry = Registry(self.workspace)
        self.service = daemon.WorkspaceDaemon(self.registry, self.temp / "unused.sock", Event())
        self.old, self.new = self.session(), self.session()
        self.library_id = self.service.tool(self.old, "bind_library", {})["library_id"]
        self.service.tool(self.old, "create_concept", {"concept_ip": "A", "name": "A", "understanding": "topic"})
        self.service.tool(self.old, "create_entry", {"entry_ip": "A-1", **ENTRY, "belief": "before"})
        self.request_id = self.service.tool(self.new, "bind_library", {"library_id": self.library_id})["request_id"]
        self.write_args = {"entry_ip": "A-1", "belief": "old owner write"}
        self.path = self.registry.library_path(self.library_id)

    def session(self):
        server, peer = socket.socketpair()
        self.addCleanup(server.close)
        self.addCleanup(peer.close)
        session_id = self.service.open_session(server)
        self.addCleanup(self.service.close_session, session_id)
        return session_id

    def approve(self):
        return self.service.admin("admin_approve_request", {"request_id": self.request_id})

    def write(self):
        return self.service.tool(self.old, "update_entry", self.write_args)

    def test_failed_rename_receipt_write_rolls_back_both_names_and_audits(self):
        with store.transaction(self.path, write=True) as db:
            db.execute(
                """CREATE TRIGGER reject_rename BEFORE INSERT ON idempotency_records
                   BEGIN SELECT RAISE(ABORT, 'simulated receipt failure'); END"""
            )
        rename = {"name": "新名称", "request_id": "rename-retry"}
        self.assert_error("STORAGE_ERROR", self.service.tool, self.old, "rename_library", rename)
        self.assertIsNone(self.service.tool(self.old, "view_index", {})["library_name"])
        self.assertIsNone(self.registry.get_library(self.library_id)["library_name"])
        for db_path, table in ((self.path, "audit_log"), (self.registry.db_path, "registry_audit")):
            self.assertEqual(db_rows(db_path, f"SELECT action FROM {table} WHERE action = 'rename'"), [])
        self.assertEqual(db_rows(self.path, "SELECT * FROM idempotency_records"), [])
        with store.transaction(self.path, write=True) as db:
            db.execute("DROP TRIGGER reject_rename")
        receipt = self.service.tool(self.old, "rename_library", rename)
        self.assertEqual(receipt["library_name"], "新名称")
        self.approve()
        self.assert_error("SESSION_REBOUND", self.service.tool, self.old, "rename_library", rename)
        self.assertEqual(self.service.tool(self.new, "rename_library", rename), receipt)

    def test_concurrent_subject_renames_and_discovery_serialize_consistently(self):
        other = self.session()
        other_id = self.service.tool(other, "bind_library", {"name": "另一主体"})["library_id"]
        rename = {"name": "共享主体"}
        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(self.service.tool, self.old, "rename_library", rename)
            second = pool.submit(self.service.admin, "admin_rename", rename | {"library_id": other_id})
            reads = pool.submit(self.service.tool, self.new, "list_libraries", {})
            receipts = [first.result(TIMEOUT), second.result(TIMEOUT)]
            self.assertEqual(len(reads.result(TIMEOUT)["libraries"]), 2)
        warnings = [receipt for receipt in receipts if "duplicate_name_library_ids" in receipt]
        self.assertEqual(len(warnings), 1)
        winner, = warnings
        self.assertEqual(winner["duplicate_name_library_ids"],
                         list({self.library_id, other_id} - {winner["library_id"]}))
        for session in (self.old, other):
            self.assertEqual(self.service.tool(session, "view_index", {})["library_name"], "共享主体")

    def test_in_flight_old_write_commits_before_approval_enters_same_library_gate(self):
        staged, allow_commit, approval_waiting = Event(), Event(), Event()
        real_write = LibraryEngine._write_entry
        real_gate = self.service._gate
        real_approve = self.registry.approve_request
        gate = real_gate(self.library_id)
        main = current_thread()

        def pause_before_commit(engine, db, args):
            result = real_write(engine, db, args)
            staged.set()
            if not allow_commit.wait(TIMEOUT):
                raise AssertionError("Test did not release the old write")
            return result

        def report_approval_wait(library_id):
            result = real_gate(library_id)
            if current_thread() is main:
                self.assertIs(result, gate)
                self.assertTrue(gate.locked(), "Approval used a gate the old write did not hold")
                approval_waiting.set()
            return result

        def verify_before_approval(*args):
            self.assertEqual(db_rows(self.path, "SELECT belief FROM entries"), [("old owner write",)])
            return real_approve(*args)

        with (patch.object(LibraryEngine, "_write_entry", pause_before_commit),
              patch.object(self.service, "_gate", side_effect=report_approval_wait),
              patch.object(self.registry, "approve_request", side_effect=verify_before_approval),
              ThreadPoolExecutor(max_workers=2) as executor):
            old_write = executor.submit(self.write)

            def release_after_approval_is_queued():
                try:
                    self.assertTrue(approval_waiting.wait(TIMEOUT), "Approval never reached the held gate")
                    self.assertEqual(db_rows(self.path, "SELECT belief FROM entries"), [("before",)])
                finally:
                    allow_commit.set()

            release = executor.submit(release_after_approval_is_queued)
            try:
                self.assertTrue(staged.wait(TIMEOUT), "Old write never reached the commit boundary")
                self.assertEqual(self.approve()["status"], "bound")
            finally:
                allow_commit.set()
            release.result(timeout=TIMEOUT)
            self.assertEqual(old_write.result(timeout=TIMEOUT)["status"], "update")
        self.assertEqual(self.service.tool(self.new, "query_entry", {"entry_ip": "A-1"})["belief"], "old owner write")
        self.assert_error("SESSION_REBOUND", self.write)

    def test_old_write_captured_before_approval_cannot_commit_after_handoff(self):
        captured, enter_gate = Event(), Event()
        real_gate = self.service._gate
        main = current_thread()

        @contextmanager
        def delay_old_write(library_id):
            gate = real_gate(library_id)
            if current_thread() is not main:
                captured.set()
                if not enter_gate.wait(TIMEOUT):
                    raise AssertionError("Test did not release captured old write")
            with gate:
                yield

        with patch.object(self.service, "_gate", side_effect=delay_old_write), ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(self.write)
            try:
                self.assertTrue(captured.wait(TIMEOUT), "Old write never captured its binding")
                self.assertEqual(self.approve()["status"], "bound")
            finally:
                enter_gate.set()
            self.assert_error("SESSION_REBOUND", future.result, timeout=TIMEOUT)
        self.assertEqual(self.service.tool(self.new, "query_entry", {"entry_ip": "A-1"})["belief"], "before")
        self.assertEqual(db_rows(self.path, "SELECT action FROM audit_log ORDER BY seq"), [("create",), ("create",)])
