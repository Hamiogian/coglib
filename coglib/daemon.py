"""Workspace daemon and newline-delimited Unix socket RPC client."""

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
from queue import SimpleQueue
import re
import select
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import tempfile
from threading import Event, Lock, Thread
import time
from uuid import uuid4
from weakref import WeakValueDictionary

from . import contract, errors, store
from .engine import DEFAULT_PART_BYTES, WRITE_ACTIONS, LibraryEngine
from .registry import Registry

_LOG = logging.getLogger(__name__)
_ADMIN_READS = {"admin_inspect", "admin_entry", "admin_search"}
_ADMIN_WRITES = {"admin_write", "admin_force_unbind", "admin_restore", "admin_delete_library"}


def _validate_logical_session_id(session_id) -> None:
    if not isinstance(session_id, str) or not re.fullmatch(
        r"[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9._:-]{1,95}", session_id,
    ):
        raise contract.error(errors.INVALID_ARGUMENT, field="session_id", reason="invalid logical session_id")


def canonical_workspace(path) -> Path:
    return Path(os.path.realpath(path))


def _workspace_fs_id(workspace: Path) -> str:
    info = canonical_workspace(workspace).stat()
    return f"{info.st_dev}:{info.st_ino}"


def _workspace_hash(workspace: Path) -> str:
    return hashlib.sha256(_workspace_fs_id(workspace).encode("ascii")).hexdigest()[:24]


def _fallback_dir(workspace_hash: str) -> Path:
    return Path("/tmp") / f"coglib-{os.getuid()}" / workspace_hash


def _runtime_path(workspace: Path) -> Path:
    configured = os.environ.get("XDG_RUNTIME_DIR")
    workspace_hash = _workspace_hash(workspace)
    if configured and Path(configured).is_dir() and os.access(configured, os.W_OK | os.X_OK):
        return Path(configured).resolve() / "coglib" / workspace_hash
    return _fallback_dir(workspace_hash)


def _check_runtime_directory(path: Path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise PermissionError(contract.STORAGE_ERROR_REASONS["unsafe_runtime_directory"].format(path=path))
    return info


def _make_private(directory: Path) -> Path:
    for path in (directory.parent, directory):
        path.mkdir(mode=0o700, exist_ok=True)
        info = _check_runtime_directory(path)
        if stat.S_IMODE(info.st_mode) != 0o700:
            path.chmod(0o700)
    return directory


def runtime_dir(workspace: Path) -> Path:
    workspace.mkdir(parents=True, exist_ok=True)
    return _make_private(_runtime_path(workspace))


@contextmanager
def _lock_file(path: Path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _socket_address(path: Path):
    if len(os.fsencode(path)) < 108:
        yield str(path)
        return
    # Linux limits the address string, even when the underlying path is valid.
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield f"/proc/self/fd/{fd}/{path.name}"
    finally:
        os.close(fd)


def _peer_uid(connection: socket.socket) -> int:
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _, uid, _ = struct.unpack("3i", credentials)
    return uid


class DaemonClient:
    """One RPC connection, optionally promoted to a persistent MCP session."""

    def __init__(self, socket_path: Path, timeout: float | None = None):
        self.socket_path = socket_path
        self.timeout = timeout
        self.session_id = None
        self._socket = None
        self._reader = None
        self._socket_lock = Lock()
        self._interrupted = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None
        with self._socket_lock:
            if self._socket is not None:
                self._socket.close()
                self._socket = None
        self.session_id = None

    def interrupt(self) -> None:
        """Wake an in-flight request without closing its buffered reader from another thread."""
        with self._socket_lock:
            self._interrupted = True
            if self._socket is not None:
                try:
                    self._socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def request(self, method: str, **params):
        try:
            with self._socket_lock:
                if self._interrupted:
                    raise ConnectionAbortedError(contract.STORAGE_ERROR_REASONS["connection_interrupted"])
                connecting = self._socket is None
                if connecting:
                    self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    self._socket.settimeout(self.timeout)
            if connecting:
                directory = Path(os.path.abspath(self.socket_path.parent))
                fallback_root = _fallback_dir(directory.name).parent
                if not directory.is_relative_to(fallback_root):
                    directory = directory.resolve()
                if directory.is_relative_to(fallback_root):
                    _check_runtime_directory(fallback_root)
                    _check_runtime_directory(directory)
                with _socket_address(self.socket_path) as address:
                    self._socket.connect(address)
                if _peer_uid(self._socket) != os.getuid():
                    raise PermissionError(contract.STORAGE_ERROR_REASONS["peer_uid"])
                with self._socket_lock:
                    if self._interrupted:
                        raise ConnectionAbortedError(contract.STORAGE_ERROR_REASONS["connection_interrupted"])
                self._reader = self._socket.makefile("rb")
            self._socket.sendall(store.json_text({"method": method, "params": params}).encode("ascii") + b"\n")
            response = json.loads(self._reader.readline())
            if "error" in response:
                raise errors.CoglibError(**response["error"])
            return response["result"]
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
            self.close()
            reason = contract.STORAGE_ERROR_REASONS["connection"].format(socket_path=self.socket_path, error=exc)
            raise contract.error(errors.STORAGE_ERROR, reason=reason) from exc

    def hello(self, session_id: str | None = None) -> str:
        if self.session_id is None:
            params = {"session_id": session_id} if session_id is not None else {}
            self.session_id = self.request("hello", **params)["session_id"]
        return self.session_id

    def call_tool(
        self, name: str, arguments: dict, *, part_bytes: int = DEFAULT_PART_BYTES, session_id: str | None = None
    ) -> dict:
        self.hello(session_id=session_id)
        options = {"part_bytes": part_bytes} if name == "view_index" and part_bytes != DEFAULT_PART_BYTES else {}
        return self.request("tool_call", name=name, arguments=arguments, **options)


def daemon_health(workspace: Path, socket_path: Path | None = None, timeout: float = 0.25) -> dict | None:
    workspace = canonical_workspace(workspace)
    try:
        if socket_path is None:
            socket_path = _runtime_path(workspace) / "daemon.sock"
        with DaemonClient(socket_path, timeout) as client:
            result = client.request("ping")
        if result["workspace_fs_id"] == _workspace_fs_id(workspace):
            return result
    except (errors.CoglibError, OSError, KeyError, TypeError):
        pass
    return None


def _find_daemon(workspace: Path, preferred: Path, timeout: float = 0.25) -> tuple[Path, dict] | None:
    if health := daemon_health(workspace, preferred, timeout):
        return preferred, health
    # A login shell and systemd can select different native runtime directories.
    pointer = _read_pointer(workspace)
    if pointer is not None:
        pointed = Path(pointer["admin_socket" if preferred.name == "admin.sock" else "socket"])
        if (
            pointed != preferred and pointed.is_absolute() and pointed.name == preferred.name
            and pointed.parent.name == preferred.parent.name
        ):
            if health := daemon_health(workspace, pointed, timeout):
                return pointed, health
    return None


def ensure_daemon_running(workspace: Path, timeout: float = 10.0, *, admin: bool = False) -> Path:
    ws = canonical_workspace(workspace)
    socket_name = "admin.sock" if admin else "daemon.sock"
    try:
        ws.mkdir(parents=True, exist_ok=True)
        socket_path = _runtime_path(ws) / socket_name
        if running := _find_daemon(ws, socket_path):
            return running[0]
        directory = runtime_dir(ws)
        socket_path = directory / socket_name
        with _lock_file(directory / "startup.lock") as startup_lock:
            fcntl.flock(startup_lock, fcntl.LOCK_EX)
            if running := _find_daemon(ws, socket_path):
                return running[0]
            child_env = os.environ.copy()
            if child_env.get("XDG_RUNTIME_DIR"):
                child_env["XDG_RUNTIME_DIR"] = os.path.abspath(child_env["XDG_RUNTIME_DIR"])
            log_path = directory / "daemon.log"
            with log_path.open("ab") as log:
                child = subprocess.Popen(
                    [sys.executable, "-m", "coglib.daemon", "--workspace", str(ws)],
                    cwd=Path(__file__).resolve().parents[1], env=child_env, start_new_session=True,
                    close_fds=True, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                )
            deadline = time.monotonic() + timeout
            try:
                while (remaining := deadline - time.monotonic()) > 0:
                    if running := _find_daemon(ws, socket_path, min(remaining, 0.25)):
                        return running[0]
                    if (exit_code := child.poll()) not in (None, 0):
                        raise contract.error(
                            errors.STORAGE_ERROR, reason=contract.STORAGE_ERROR_REASONS["daemon_exit"].format(
                                exit_code=exit_code, log_path=log_path,
                            ),
                        )
                    time.sleep(min(0.05, remaining))
                raise contract.error(errors.STORAGE_ERROR, reason=contract.STORAGE_ERROR_REASONS["startup_timeout"].format(
                    log_path=log_path,
                ))
            finally:
                if child.poll() is None:
                    Thread(target=child.wait, daemon=True).start()
    except OSError as exc:
        raise contract.error(errors.STORAGE_ERROR, reason=str(exc)) from exc


def workspace_status(workspace: Path) -> dict:
    ws = canonical_workspace(workspace)
    directory = _runtime_path(ws) if ws.is_dir() else None
    if directory is not None:
        if running := _find_daemon(ws, directory / "admin.sock"):
            with DaemonClient(running[0]) as client:
                return {"locale": "en", **client.request("admin_status")}

    libraries = pending = 0
    db_path = ws / ".coglib" / "registry.db"
    # Offline status also works before the workspace has ever been initialized.
    if db_path.is_file():
        with store.transaction(db_path) as db:
            libraries = db.execute("SELECT count(*) FROM libraries WHERE status = 'active'").fetchone()[0]
            pending = db.execute(
                """SELECT count(*) FROM bind_requests AS r JOIN libraries AS l USING (library_id)
                   WHERE r.status = 'pending' AND l.status = 'active'
                     AND r.expected_binding_generation = l.binding_generation"""
            ).fetchone()[0]
    return {
        "running": False, "workspace": str(ws), "pid": None, "locale": contract.LOCALE,
        "workspace_fs_id": _workspace_fs_id(ws) if directory is not None else None,
        "socket": str(directory / "daemon.sock") if directory is not None else None,
        "admin_socket": str(directory / "admin.sock") if directory is not None else None,
        "libraries_count": libraries, "pending_requests_count": pending,
    }


def stop_daemon(workspace: Path, timeout: float | None = None) -> dict:
    ws = canonical_workspace(workspace)
    running = _find_daemon(ws, _runtime_path(ws) / "admin.sock") if ws.is_dir() else None
    if running is None:
        return {"status": "not_running", "workspace": str(ws)}
    socket_path, health = running
    with DaemonClient(socket_path) as client:
        result = client.request("admin_stop_daemon")
    deadline = None if timeout is None else time.monotonic() + timeout
    # The daemon removes its pointer at the end of shutdown, after draining work.
    while True:
        pointer = _read_pointer(ws)
        if pointer is None:
            try:
                with socket_path.with_name("daemon.lock").open("rb") as lock:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return result
            except FileNotFoundError:
                return result
            except BlockingIOError:
                pass
        elif pointer["pid"] != health["pid"]:
            return result
        if deadline is not None and time.monotonic() >= deadline:
            raise contract.error(errors.STORAGE_ERROR, reason="daemon shutdown timed out")
        time.sleep(0.05)


def _read_pointer(workspace: Path) -> dict | None:
    try:
        pointer = json.loads((workspace / ".coglib" / "runtime.json").read_text(encoding="utf-8"))
        if (
            type(pointer) is dict and pointer.get("workspace_fs_id") == _workspace_fs_id(workspace)
            and type(pointer.get("pid")) is int and isinstance(pointer.get("socket"), str)
            and isinstance(pointer.get("admin_socket"), str)
        ):
            return pointer
    except (OSError, ValueError):
        pass
    return None


def _write_json(path: Path, info: dict) -> None:
    temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    temp_path = Path(temp.name)
    try:
        with temp:
            temp.write(store.json_text(info) + "\n")
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _read_diary_thresholds(path: Path) -> dict:
    try:
        try:
            values = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            values = contract.DEFAULT_DIARY_THRESHOLDS.copy()
        for key in contract.DEFAULT_DIARY_THRESHOLDS:
            if (value := os.getenv("COGLIB_DIARY_" + key.upper())) is not None:
                values[key] = int(value)
        contract.validate_diary_thresholds(**values)
        return values
    except (ValueError, TypeError, errors.CoglibError):
        print("Invalid diary thresholds; using workspace defaults.", file=sys.stderr)
        return contract.DEFAULT_DIARY_THRESHOLDS.copy()


class WorkspaceDaemon:
    def __init__(self, registry: Registry, socket_path: Path, stopping: Event):
        self.registry = registry
        self.thresholds_path = registry.root / "diary-thresholds.json"
        self.diary_thresholds = _read_diary_thresholds(self.thresholds_path)
        self.workspace_fs_id = _workspace_fs_id(registry.workspace)
        self.socket_path = socket_path
        self.admin_socket_path = socket_path.with_name("admin.sock")
        self.stopping = stopping
        self.started_at = store.now()
        self.online_sessions: set[str] = set()
        self.session_last_bound_library: dict[str, str] = {}
        self._session_seen_entries: dict[tuple[str, str], set[str]] = {}
        self._session_sockets: dict[str, set[socket.socket]] = {}
        self._binding_lock = Lock()
        self._gates = WeakValueDictionary()
        self._gates_lock = Lock()

    def runtime_info(self) -> dict:
        return {
            "workspace": str(self.registry.workspace), "workspace_fs_id": self.workspace_fs_id,
            "socket": str(self.socket_path), "admin_socket": str(self.admin_socket_path),
            "pid": os.getpid(), "started_at": self.started_at, "version": contract.SERVER_VERSION,
        }

    def open_session(self, connection: socket.socket, session_id: str | None = None) -> str:
        if session_id is None:
            session_id = f"S-{uuid4().hex[:16]}"
        else:
            _validate_logical_session_id(session_id)
        with self._binding_lock:
            if (binding := self.registry.get_binding(session_id)) is not None:
                self.session_last_bound_library[session_id] = binding["library_id"]
            self.online_sessions.add(session_id)
            self._session_sockets.setdefault(session_id, set()).add(connection)
        return session_id

    def close_session(self, session_id: str, connection: socket.socket | None = None) -> None:
        with self._binding_lock:
            if connection is not None:
                sockets = self._session_sockets.get(session_id, set())
                sockets.discard(connection)
                if sockets:
                    return
            self.online_sessions.discard(session_id)
            self._session_sockets.pop(session_id, None)
            self.session_last_bound_library.pop(session_id, None)
            for key in [k for k in self._session_seen_entries if k[0] == session_id]:
                self._session_seen_entries.pop(key, None)
            self.registry.expire_requests_for_session(session_id)

    def _is_live(self, session_id: str) -> bool:
        if session_id not in self.online_sessions:
            return False
        # EOF can reach the kernel while the reader is waiting for the binding lock.
        for connection in self._session_sockets.get(session_id, ()):
            try:
                poller = select.poll()
                poller.register(connection, select.POLLRDHUP)
                if not poller.poll(0):
                    return True
            except (OSError, ValueError):
                continue
        return False

    def _gate(self, library_id: str):
        with self._gates_lock:
            gate = self._gates.get(library_id)
            if gate is None:
                gate = self._gates[library_id] = Lock()
            return gate

    def _engine(self, library_id: str, *, seen_entry_ids: set[str] | None = None) -> LibraryEngine:
        return LibraryEngine(self.registry.library_path(library_id), library_id,
                             seen_entry_ids=seen_entry_ids, **self.diary_thresholds)

    def _check_running(self) -> None:
        if self.stopping.is_set():
            raise contract.error(errors.STORAGE_ERROR, reason=contract.STORAGE_ERROR_REASONS["daemon_stopping"])

    def _bind(self, session_id: str, args: dict) -> dict:
        if "library_id" in args:
            with self._gate(args["library_id"]), self._binding_lock:
                self._check_running()
                if not self._is_live(session_id):
                    raise contract.error(errors.APPROVAL_EXPIRED)
                return self.registry.request_takeover(session_id, **args)
        with self._binding_lock:
            self._check_running()
            if not self._is_live(session_id):
                raise contract.error(errors.APPROVAL_EXPIRED)
            binding = self.registry.get_binding(session_id)
            if binding is None:
                result = self.registry.create_library(session_id, **args)
                self.session_last_bound_library[session_id] = result["library_id"]
                return result
        library_id = binding["library_id"]
        # A creation replay reads the library's current reviews in Stage 2.
        with self._gate(library_id), self._binding_lock:
            self._check_running()
            self.registry.assert_binding(library_id, session_id, binding["binding_generation"])
            return self.registry.create_library(session_id, **args)

    def _online(self) -> set[str]:
        with self._binding_lock:
            return {session_id for session_id in self.online_sessions if self._is_live(session_id)}

    def tool(self, session_id: str, name: str, arguments: dict, *, part_bytes: int = DEFAULT_PART_BYTES) -> dict:
        args = contract.validate_tool_args(name, arguments)
        if name == "coglib_guide":
            return contract.build_guide_payload()
        if name == "list_libraries":
            return {"libraries": self.registry.list_libraries(**args, online_sessions=self._online())}
        if name == "bind_library":
            return self._bind(session_id, args)

        with self._binding_lock:
            binding = self.registry.get_binding(session_id)
            library_id = binding["library_id"] if binding else self.session_last_bound_library.get(session_id)
        if library_id is None:
            raise contract.error(errors.BINDING_REQUIRED)
        with self._gate(library_id):
            self._check_running()
            if binding is None:
                raise contract.error(errors.SESSION_REBOUND, library_id=library_id)
            self.registry.assert_binding(library_id, session_id, binding["binding_generation"])
            # Ownership changes also require this gate, so the check holds through commit.
            if name == "rename_library":
                return self.registry.rename_library(library_id, **args, actor=session_id)
            with self._binding_lock:
                seen = self._session_seen_entries.setdefault((session_id, library_id), set())
            engine = self._engine(library_id, seen_entry_ids=seen)
            if name in WRITE_ACTIONS:
                return engine.mutate(name, args, actor=session_id)
            if name == "view_index":
                return engine.view_index(**args, part_bytes=part_bytes)
            return getattr(engine, name)(**args)

    def _decide(self, request_id: str, approve: bool) -> dict:
        request = self.registry.get_request(request_id)
        library_id = request["library_id"]
        with self._gate(library_id), self._binding_lock:
            self._check_running()
            if not approve:
                return self.registry.deny_request(request_id)
            result = self.registry.approve_request(request_id, self._is_live)
            # Leave the previous owner's last binding in place for revocation errors.
            self.session_last_bound_library[request["requester_session_id"]] = library_id
            return result

    def _snapshot(self, library_id: str, path: str | None = None, *, operation: str = "snapshot") -> Path:
        snapshot_dir = self.registry.snapshots_dir
        if path is None:
            path = snapshot_dir / f"{library_id}-{operation}-{uuid4().hex}.db"
        path = Path(path)
        destination = path.parent.resolve() / path.name
        if (
            (destination.is_relative_to(self.registry.root.resolve())
             and not destination.is_relative_to(snapshot_dir.resolve()))
            or destination.is_relative_to(self.socket_path.parent)
        ):
            raise contract.error(errors.INVALID_ARGUMENT, field="path", reason="destination is managed by the daemon")
        return store.backup_sqlite_db(self.registry.library_path(library_id), destination)

    def _admin_log(self, library_id: str, limit: int = 50) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 2**63 - 1:
            raise contract.error(errors.INVALID_ARGUMENT, field="limit")
        active, records = self.registry.library_audit(library_id, limit)
        if active:
            with store.transaction(self.registry.library_path(library_id)) as db:
                rows = db.execute("SELECT * FROM audit_log ORDER BY timestamp DESC, seq DESC LIMIT ?", (limit,))
                records.extend(
                    {"seq": row["seq"], "timestamp": row["timestamp"], "actor": row["actor"],
                     "tool": row["tool"], "action": row["action"], "summary": json.loads(row["summary_json"]),
                     "source": "library"}
                    for row in rows
                )
        elif not records:
            raise contract.error(errors.LIBRARY_NOT_FOUND, library_id=library_id)
        # Ties within a source retain the sequence in which the events were recorded.
        records.sort(key=lambda row: (row["timestamp"], row["source"], row["seq"]))
        return records[-limit:]

    def _admin_library(self, method: str, library_id: str, **params):
        with self._gate(library_id):
            self._check_running()
            if method == "admin_log":
                return self._admin_log(library_id, **params)
            self.registry.get_library(library_id)
            if method == "admin_rename":
                args = contract.validate_tool_args("rename_library", params)
                if "request_id" in args:
                    raise contract.error(errors.INVALID_ARGUMENT, field="request_id")
                return self.registry.rename_library(library_id, **args, actor="admin")
            engine = self._engine(library_id)
            if method in _ADMIN_READS:
                return getattr(engine, method)(**params)
            if method == "admin_snapshot":
                return {"library_id": library_id, "snapshot_path": str(self._snapshot(library_id, **params))}

            if method == "admin_write":
                action = params.pop("action", None)
                if action not in ("create", "update", "delete"):
                    raise contract.error(errors.INVALID_ARGUMENT, field="action")
                tool = f"{action}_entry"
                contract.validate_tool_args(tool, params)
            backup = self._snapshot(library_id, operation=f"pre-{method.removeprefix('admin_').replace('_', '-')}")
            if method == "admin_write":
                result = engine.mutate(tool, params, actor="admin")
            elif method == "admin_restore":
                result = store.restore_library_db(engine.db_path, Path(params["snapshot_path"]))
            else:
                with self._binding_lock:
                    if method == "admin_force_unbind":
                        result = self.registry.force_unbind(library_id)
                    else:
                        self.registry.begin_delete_library(library_id)
                if method == "admin_delete_library":
                    result = self.registry.finalize_delete_library(library_id)
            return {**result, "backup_path": str(backup)}

    def admin(self, method: str, params: dict):
        self._check_running()
        if method == "admin_diary_thresholds":
            with self._binding_lock:
                if params:
                    contract.validate_diary_thresholds(**params)
                    _write_json(self.thresholds_path, params)
                    self.diary_thresholds = _read_diary_thresholds(self.thresholds_path)
                return self.diary_thresholds.copy()
        if method == "admin_status":
            online = self._online()
            return {
                **self.runtime_info(), "running": True, "locale": contract.LOCALE,
                "libraries_count": len(self.registry.list_libraries(online_sessions=online)),
                "pending_requests_count": len(self.registry.list_pending_requests(online)),
            }
        if method == "admin_list":
            return {"libraries": self.registry.list_libraries(**params, online_sessions=self._online())}
        if method == "admin_requests":
            return {"requests": self.registry.list_pending_requests(self._online())}
        if method in ("admin_approve_request", "admin_deny_request"):
            return self._decide(**params, approve=method == "admin_approve_request")
        if method == "admin_brief":
            library = self.registry.get_library(**params)
            brief = contract.build_attention_brief(library["library_id"], library["library_name"])
            section = contract.build_system_section(library["library_id"], library["library_name"])
            return {
                "library_id": library["library_id"], "library_name": library["library_name"],
                "brief": brief, "system_section": section,
            }
        if method in _ADMIN_READS or method in _ADMIN_WRITES or method in ("admin_snapshot", "admin_log", "admin_rename"):
            return self._admin_library(method, **params)
        if method == "admin_stop_daemon":
            self.stopping.set()
            return {"status": "stopped", "workspace": str(self.registry.workspace)}
        raise contract.error(errors.INVALID_ARGUMENT, field="method", reason="unknown daemon method")


class _ConnectionHandler(socketserver.StreamRequestHandler):
    def setup(self):
        # An unread response must not hold shutdown after the tool has released its gate.
        self.request.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, struct.pack("@ll", 2, 0))
        super().setup()

    def _read(self):
        line = self.rfile.readline()
        return json.loads(line) if line else None

    def _reply(self, dispatch, message) -> None:
        try:
            if not isinstance(message, dict) or not isinstance(message.get("method"), str):
                raise contract.error(errors.INVALID_ARGUMENT, field="method")
            params = message.get("params", {})
            if not isinstance(params, dict):
                raise contract.error(errors.INVALID_ARGUMENT, field="params")
            response = {"result": dispatch(message["method"], params)}
        except errors.CoglibError as exc:
            response = {"error": exc.to_payload()}
        except (TypeError, KeyError, ValueError, RecursionError) as exc:
            response = {"error": contract.error(errors.INVALID_ARGUMENT, reason=str(exc)).to_payload()}
        except Exception:
            _LOG.exception("Daemon RPC failed")
            response = {"error": contract.error(errors.STORAGE_ERROR).to_payload()}
        self.wfile.write(store.json_text(response).encode("ascii") + b"\n")

    def _session(self, params: dict):
        daemon = self.server.daemon
        try:
            if set(params) - {"session_id"}:
                raise contract.error(errors.INVALID_ARGUMENT, field="params")
            logical_id = params.get("session_id")
            if logical_id is not None:
                _validate_logical_session_id(logical_id)
            daemon._check_running()
            session_id = daemon.open_session(self.request, session_id=logical_id)
        except errors.CoglibError as exc:
            self.wfile.write(store.json_text({"error": exc.to_payload()}).encode("ascii") + b"\n")
            return
        jobs = SimpleQueue()
        disconnected = Event()

        def dispatch(method, params):
            daemon._check_running()
            if method == "ping":
                return daemon.runtime_info()
            if method != "tool_call":
                raise contract.error(errors.INVALID_ARGUMENT, field="method")
            return daemon.tool(session_id, **params)

        def run_tools():
            while (message := jobs.get()) is not None and not disconnected.is_set():
                try:
                    self._reply(dispatch, message)
                except OSError:
                    return

        worker = Thread(target=run_tools)
        try:
            self._reply(lambda *_: {"session_id": session_id, "locale": contract.LOCALE}, {"method": "hello"})
            worker.start()
            # Keep reading while a tool runs so EOF expires requests even with a busy gate.
            while (message := self._read()) is not None:
                jobs.put(message)
        finally:
            disconnected.set()
            jobs.put(None)
            try:
                daemon.close_session(session_id, self.request)
            finally:
                if worker.ident is not None:
                    worker.join()

    def handle(self):
        try:
            message = self._read()
            if message is None:
                return
            if (
                not self.server.admin_only and isinstance(message, dict) and message.get("method") == "hello"
                and isinstance(message.get("params", {}), dict)
            ):
                self._session(message.get("params", {}))
                return

            def dispatch(method, params):
                daemon = self.server.daemon
                daemon._check_running()
                if method == "ping":
                    return daemon.runtime_info()
                if self.server.admin_only and method.startswith("admin_"):
                    return daemon.admin(method, params)
                raise contract.error(errors.INVALID_ARGUMENT, field="method", reason="method unavailable on this socket")

            self._reply(dispatch, message)
        except (OSError, ValueError, RecursionError):
            pass

    def finish(self):
        try:
            super().finish()
        finally:
            self.server.forget(self.request)


class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    timeout = 0.1

    def __init__(self, daemon: WorkspaceDaemon, address: str, *, admin_only: bool):
        self.daemon = daemon
        self.admin_only = admin_only
        self._connections = set()
        self._connections_lock = Lock()
        super().__init__(address, _ConnectionHandler, bind_and_activate=False)

    def verify_request(self, request, client_address):
        try:
            return _peer_uid(request) == os.getuid()
        except OSError:
            return False

    def process_request(self, request, client_address):
        if self.daemon.stopping.is_set():
            self.shutdown_request(request)
            return
        with self._connections_lock:
            self._connections.add(request)
        super().process_request(request, client_address)

    def forget(self, request):
        with self._connections_lock:
            self._connections.discard(request)

    def server_close(self):
        self.socket.close()
        with self._connections_lock:
            for connection in self._connections:
                try:
                    connection.shutdown(socket.SHUT_RD)
                except OSError:
                    pass
        super().server_close()


def _serve(workspace: Path) -> None:
    directory = runtime_dir(workspace)
    socket_path = directory / "daemon.sock"
    pointer = workspace / ".coglib" / "runtime.json"
    with ExitStack() as locks:
        daemon_lock = locks.enter_context(_lock_file(directory / "daemon.lock"))
        try:
            fcntl.flock(daemon_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Coordinate launchers with different XDG_RUNTIME_DIR values on one native lock.
            fallback = _fallback_dir(directory.name)
            if directory != fallback:
                workspace_lock = locks.enter_context(_lock_file(_make_private(fallback) / "daemon.lock"))
                fcntl.flock(workspace_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        stopping = Event()

        def stop(*_):
            stopping.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        socket_paths = (socket_path, directory / "admin.sock")
        try:
            for path in socket_paths:
                path.unlink(missing_ok=True)
            registry = Registry(workspace)
            registry.reconcile_on_startup()
            daemon = WorkspaceDaemon(registry, socket_path, stopping)
            with ExitStack() as listeners:
                servers = []
                for path in socket_paths:
                    with _socket_address(path) as address:
                        server = listeners.enter_context(_UnixServer(daemon, address, admin_only=path != socket_path))
                        server.server_bind()
                    path.chmod(0o600)
                    server.server_activate()
                    servers.append(server)
                _write_json(pointer, daemon.runtime_info())
                while not stopping.is_set():
                    readable, _, _ = select.select(servers, [], [], 0.1)
                    for server in readable:
                        server.handle_request()
        finally:
            for path in socket_paths:
                path.unlink(missing_ok=True)
            pointer.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the local coglib workspace daemon.")
    parser.add_argument("--workspace", default=os.environ.get("COGLIB_WORKSPACE", os.getcwd()))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    try:
        _serve(canonical_workspace(args.workspace))
    except (errors.CoglibError, OSError):
        _LOG.exception("Could not run the workspace daemon")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
