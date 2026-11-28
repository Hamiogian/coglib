"""Workspace catalog, durable ownership, and transactional takeover requests."""

from collections.abc import Callable, Set
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
from threading import Lock
from uuid import uuid4

from . import errors as codes
from .contract import DUPLICATE_NAME_WARNING, PENDING_APPROVAL_MESSAGE, error, validate_tool_args
from .store import (
    append_audit, fsync_path, init_library_db, json_text, migrate_library_db, now, record_request, remove_db_files,
    request_receipt, set_meta, transaction,
)
from .tokens import canonical_args_json, validate_non_blank_text

_REGISTRY_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS libraries(
        library_id TEXT PRIMARY KEY, library_name TEXT, created_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('active','deleting')), bound_session_id TEXT,
        binding_generation INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_active_bound_session ON libraries(bound_session_id)
    WHERE status = 'active' AND bound_session_id IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS bind_requests(
        request_id TEXT PRIMARY KEY, library_id TEXT NOT NULL, requester_session_id TEXT NOT NULL,
        expected_binding_generation INTEGER NOT NULL, reason TEXT,
        status TEXT NOT NULL CHECK(status IN ('pending','approved','denied','expired','superseded')),
        created_at TEXT NOT NULL, resolved_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS create_idempotency(
        request_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, canonical_args TEXT NOT NULL,
        library_id TEXT NOT NULL, library_name TEXT, created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS registry_audit(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, actor TEXT NOT NULL,
        action TEXT NOT NULL, details_json TEXT NOT NULL, tool TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pending_session ON bind_requests(requester_session_id)
    WHERE status = 'pending'
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_pending_library ON bind_requests(library_id)
    WHERE status = 'pending'
    """,
)


def _audit(db: sqlite3.Connection, actor: str, action: str, *, tool: str | None = None, **details) -> None:
    db.execute(
        "INSERT INTO registry_audit(timestamp, actor, action, details_json, tool) VALUES (?, ?, ?, ?, ?)",
        (now(), actor, action, json_text(details), tool),
    )


def _active_library(db: sqlite3.Connection, library_id: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM libraries WHERE library_id = ? AND status = 'active'", (library_id,)
    ).fetchone()


def _require_library(db: sqlite3.Connection, library_id: str) -> sqlite3.Row:
    library = _active_library(db, library_id)
    if library is None:
        raise error(codes.LIBRARY_NOT_FOUND, library_id=library_id)
    return library


def _owned_library(db: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT * FROM libraries WHERE bound_session_id = ? AND status = 'active'", (session_id,)
    ).fetchone()


def _bound(library: sqlite3.Row) -> dict:
    return {
        "status": "bound", "library_id": library["library_id"], "library_name": library["library_name"],
    }


def _duplicate_name_fields(db: sqlite3.Connection, library_id: str, name: str | None) -> dict:
    if name is None:
        return {}
    ids = [row[0] for row in db.execute(
        """SELECT library_id FROM libraries
           WHERE status = 'active' AND library_name = ? AND library_id != ?
           ORDER BY library_id""",
        (name, library_id),
    )]
    if not ids:
        return {}
    return {"duplicate_name_library_ids": ids, "duplicate_name_warning": DUPLICATE_NAME_WARNING}


def _pending(library: sqlite3.Row, request_id: str) -> dict:
    return {
        **_bound(library), "status": "pending_approval", "request_id": request_id,
        "message": PENDING_APPROVAL_MESSAGE,
    }


def _find_request(db: sqlite3.Connection, request_id: str) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM bind_requests WHERE request_id = ?", (request_id,)).fetchone()


def _require_pending(db: sqlite3.Connection, request_id: str) -> sqlite3.Row:
    request = _find_request(db, request_id)
    if request is None:
        raise error(codes.APPROVAL_EXPIRED, request_id=request_id)
    if request["status"] == "denied":
        raise error(codes.BIND_APPROVAL_DENIED, request_id=request_id)
    if request["status"] != "pending":
        raise error(codes.APPROVAL_EXPIRED, request_id=request_id)
    return request


def _resolve_pending(db: sqlite3.Connection, column: str, value: str, status: str) -> int:
    return db.execute(
        f"UPDATE bind_requests SET status = ?, resolved_at = ? WHERE status = 'pending' AND {column} = ?",
        (status, now(), value),
    ).rowcount


def _liveness(session_id: str | None, online_sessions: Set[str]) -> str | None:
    if session_id is None:
        return None
    return "online" if session_id in online_sessions else "offline"


class Registry:
    def __init__(self, workspace: Path):
        self.workspace = Path(workspace).resolve()
        self.root = self.workspace / ".coglib"
        self.db_path = self.root / "registry.db"
        self.libraries_dir = self.root / "libraries"
        self.snapshots_dir = self.root / "snapshots"
        self._lock = Lock()
        try:
            self.libraries_dir.mkdir(parents=True, exist_ok=True)
            self.snapshots_dir.mkdir(exist_ok=True)
            with self._transaction(write=True, create=True) as db:
                for statement in _REGISTRY_SCHEMA:
                    db.execute(statement)
                if "tool" not in {row["name"] for row in db.execute("PRAGMA table_info(registry_audit)")}:
                    db.execute("ALTER TABLE registry_audit ADD COLUMN tool TEXT")
            fsync_path(self.db_path)
            fsync_path(self.root)
            fsync_path(self.workspace)
        except OSError as exc:
            raise error(codes.STORAGE_ERROR, reason=str(exc)) from exc

    @contextmanager
    def _transaction(self, **options):
        # Rename changes journal mode, which requires other registry connections to be closed.
        with self._lock, transaction(self.db_path, **options) as db:
            yield db

    def library_path(self, library_id: str) -> Path:
        if not isinstance(library_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", library_id):
            raise error(codes.LIBRARY_NOT_FOUND, library_id=library_id)
        return self.libraries_dir / f"{library_id}.db"

    def reconcile_on_startup(self) -> None:
        """Reconcile disk state before opening the daemon to requests."""
        with self._transaction(write=True) as db:
            db.execute(
                "UPDATE bind_requests SET status = 'expired', resolved_at = ? WHERE status = 'pending'",
                (now(),),
            )
        with self._transaction(write=True) as db:
            published = set()
            for row in db.execute("SELECT library_id, status FROM libraries").fetchall():
                library_id = row["library_id"]
                path = self.library_path(library_id)
                if row["status"] == "active":
                    # Open for writing so SQLite recovers a hot journal before readonly clients arrive.
                    with transaction(path, write=True):
                        pass
                    migrate_library_db(path, self.snapshots_dir / f"{library_id}-pre-v2-migration-{uuid4().hex}.db")
                    published.add(path.name)
                else:
                    self._finish_deletion(db, library_id)
            orphan_names = {
                match[1]
                for path in self.libraries_dir.iterdir()
                if (match := re.fullmatch(r"(.*\.db)(?:-(?:wal|shm|journal))?", path.name, re.DOTALL))
            } - published
            for name in sorted(orphan_names):
                remove_db_files(self.libraries_dir / name)

    def create_library(self, session_id: str, name: str | None = None, request_id: str | None = None) -> dict:
        validate_non_blank_text(session_id, "session_id")
        args = {} if name is None else {"name": name}
        if request_id is not None:
            args["request_id"] = request_id
        validate_tool_args("bind_library", args)
        canonical = canonical_args_json("bind_library", args)
        unpublished_path = None
        try:
            with self._transaction(write=True) as db:
                previous = db.execute(
                    "SELECT * FROM create_idempotency WHERE request_id = ?", (request_id,)
                ).fetchone()
                if previous is not None:
                    if previous["session_id"] != session_id or previous["canonical_args"] != canonical:
                        raise error(codes.IDEMPOTENCY_CONFLICT, request_id=request_id)
                    library = _active_library(db, previous["library_id"])
                    if library is None or library["bound_session_id"] != session_id:
                        raise error(codes.SESSION_REBOUND, library_id=previous["library_id"])
                    receipt = _bound(library) | _duplicate_name_fields(
                        db, library["library_id"], library["library_name"],
                    )
                    # A creation replay carries the reviews current at replay time.
                    from .engine import LibraryEngine

                    reminder = LibraryEngine(
                        self.library_path(library["library_id"]), library["library_id"]
                    ).get_current_pending_reviews_reminder()
                    if reminder:
                        receipt["pending_reviews_reminder"] = reminder
                    return receipt

                owner = _owned_library(db, session_id)
                if owner is not None:
                    raise error(codes.SESSION_ALREADY_BOUND, library_id=owner["library_id"])

                library_id = "L-" + uuid4().hex.upper()
                path = self.library_path(library_id)
                init_library_db(path, library_id, name)
                unpublished_path = path

                stamp = now()
                _resolve_pending(db, "requester_session_id", session_id, "superseded")
                db.execute(
                    """INSERT INTO libraries(library_id, library_name, created_at, status, bound_session_id)
                       VALUES (?, ?, ?, 'active', ?)""",
                    (library_id, name, stamp, session_id),
                )
                if request_id is not None:
                    db.execute(
                        "INSERT INTO create_idempotency VALUES (?, ?, ?, ?, ?, ?)",
                        (request_id, session_id, canonical, library_id, name, stamp),
                    )
                _audit(db, session_id, "create_library", library_id=library_id, library_name=name)
                receipt = _bound(_require_library(db, library_id)) | _duplicate_name_fields(db, library_id, name)
        except BaseException:
            if unpublished_path is not None:
                try:
                    remove_db_files(unpublished_path)
                except OSError as exc:
                    raise error(codes.STORAGE_ERROR, reason=str(exc)) from exc
            raise
        return receipt

    def rename_library(self, library_id: str, name: str, *, actor: str, request_id: str | None = None) -> dict:
        """Rename an active library under the caller's exclusive library gate."""
        tool = "rename_library"
        args = {"name": name}
        if request_id is not None:
            args["request_id"] = request_id
        validate_tool_args(tool, args)
        path = self.library_path(library_id)
        if request_id is not None:
            with transaction(path) as db:
                if (receipt := request_receipt(db, tool, args)) is not None:
                    return receipt

        with self._transaction(write=True, attach=path) as db:
            previous_name = _require_library(db, library_id)["library_name"]
            receipt = {
                "status": "renamed", "library_id": library_id,
                "previous_name": previous_name, "library_name": name,
                **_duplicate_name_fields(db, library_id, name),
            }
            db.execute("UPDATE libraries SET library_name = ? WHERE library_id = ?", (name, library_id))
            set_meta(db, "library_name", name)
            details = {"library_id": library_id, "previous_name": previous_name, "library_name": name}
            _audit(db, actor, "rename", tool=tool, **details)
            append_audit(db, actor, tool, "rename", details)
            record_request(db, tool, args, receipt)
        return receipt

    def request_takeover(
        self, session_id: str, library_id: str, reason: str | None = None, request_id: str | None = None
    ) -> dict:
        validate_non_blank_text(session_id, "session_id")
        args = {"library_id": library_id}
        if reason is not None:
            args["reason"] = reason
        if request_id is not None:
            args["request_id"] = request_id
        validate_tool_args("bind_library", args)

        with self._transaction(write=True) as db:
            previous = _find_request(db, request_id) if request_id is not None else None
            library = _active_library(db, library_id)
            if previous is not None:
                if (
                    previous["library_id"] != library_id or previous["requester_session_id"] != session_id
                    or (reason is not None and previous["reason"] != reason)
                ):
                    raise error(codes.IDEMPOTENCY_CONFLICT, request_id=request_id)
                status = previous["status"]
                if status == "denied":
                    raise error(codes.BIND_APPROVAL_DENIED, request_id=request_id)
                if status in ("expired", "superseded"):
                    raise error(codes.APPROVAL_EXPIRED, request_id=request_id)
                if status == "approved":
                    if library is None or library["bound_session_id"] != session_id:
                        raise error(codes.SESSION_REBOUND, library_id=library_id)
                    return _bound(library)
                if library is None or previous["expected_binding_generation"] != library["binding_generation"]:
                    raise error(codes.APPROVAL_EXPIRED, request_id=request_id)

            owner = _owned_library(db, session_id)
            if owner is not None:
                if owner["library_id"] == library_id:
                    return _bound(owner)
                raise error(codes.SESSION_ALREADY_BOUND, library_id=owner["library_id"])
            if library is None:
                raise error(codes.LIBRARY_NOT_FOUND, library_id=library_id)
            if previous is not None:
                return _pending(library, request_id)

            pending = db.execute(
                """SELECT request_id FROM bind_requests
                   WHERE requester_session_id = ? AND library_id = ? AND status = 'pending'
                     AND expected_binding_generation = ?""",
                (session_id, library_id, library["binding_generation"]),
            ).fetchone()
            if pending is not None:
                return _pending(library, pending["request_id"])

            _resolve_pending(db, "requester_session_id", session_id, "superseded")
            request_id = request_id if request_id is not None else "REQ-" + uuid4().hex.upper()
            db.execute(
                """INSERT INTO bind_requests VALUES (?, ?, ?, ?, ?, 'pending', ?, NULL)""",
                (request_id, library_id, session_id, library["binding_generation"], reason, now()),
            )
            _audit(db, session_id, "request_takeover", request_id=request_id, library_id=library_id)
            return _pending(library, request_id)

    def approve_request(self, request_id: str, is_requester_live_fn: Callable[[str], bool]) -> dict:
        validate_non_blank_text(request_id, "request_id")
        with self._transaction(write=True) as db:
            request = _require_pending(db, request_id)
            library_id = request["library_id"]
            library = _active_library(db, library_id)
            requester = request["requester_session_id"]
            stamp = now()
            if (
                library is None or library["binding_generation"] != request["expected_binding_generation"]
                or _owned_library(db, requester) is not None or not is_requester_live_fn(requester)
            ):
                _resolve_pending(db, "request_id", request_id, "expired")
            else:
                generation = library["binding_generation"] + 1
                db.execute(
                    "UPDATE libraries SET bound_session_id = ?, binding_generation = ? WHERE library_id = ?",
                    (requester, generation, library_id),
                )
                db.execute(
                    "UPDATE bind_requests SET status = 'approved', resolved_at = ? WHERE request_id = ?",
                    (stamp, request_id),
                )
                _resolve_pending(db, "library_id", library_id, "expired")
                _resolve_pending(db, "requester_session_id", requester, "superseded")
                _audit(
                    db, "admin", "approve_request", request_id=request_id, library_id=library_id,
                    requester_session_id=requester, binding_generation=generation,
                )
                return _bound(_require_library(db, library_id))
        raise error(codes.APPROVAL_EXPIRED, request_id=request_id)

    def deny_request(self, request_id: str) -> dict:
        validate_non_blank_text(request_id, "request_id")
        with self._transaction(write=True) as db:
            request = _require_pending(db, request_id)
            _resolve_pending(db, "request_id", request_id, "denied")
            _audit(db, "admin", "deny_request", request_id=request_id, library_id=request["library_id"])
            return {"status": "denied", "request_id": request_id, "library_id": request["library_id"]}

    def expire_requests_for_session(self, session_id: str) -> int:
        validate_non_blank_text(session_id, "session_id")
        with self._transaction(write=True) as db:
            return _resolve_pending(db, "requester_session_id", session_id, "expired")

    def force_unbind(self, library_id: str) -> dict:
        with self._transaction(write=True) as db:
            library = _require_library(db, library_id)
            generation = library["binding_generation"] + 1
            db.execute(
                "UPDATE libraries SET bound_session_id = NULL, binding_generation = ? WHERE library_id = ?",
                (generation, library_id),
            )
            _resolve_pending(db, "library_id", library_id, "expired")
            _audit(db, "admin", "force_unbind", library_id=library_id, binding_generation=generation)
            return {"library_id": library_id, "binding_status": "unbound", "binding_generation": generation}

    def get_binding(self, session_id: str) -> dict | None:
        with self._transaction() as db:
            library = _owned_library(db, session_id)
            return None if library is None else dict(library)

    def get_library(self, library_id: str) -> dict:
        with self._transaction() as db:
            return dict(_require_library(db, library_id))

    def library_audit(self, library_id: str, limit: int) -> tuple[bool, list[dict]]:
        with self._transaction() as db:
            active = _active_library(db, library_id) is not None
            rows = db.execute(
                """SELECT seq, timestamp, actor, action, details_json, tool FROM registry_audit
                   WHERE json_extract(details_json, '$.library_id') = ?
                   ORDER BY timestamp DESC, seq DESC LIMIT ?""",
                (library_id, limit),
            )
            return active, [
                {"seq": row["seq"], "timestamp": row["timestamp"], "actor": row["actor"],
                 "action": row["action"], "summary": json.loads(row["details_json"]), "source": "registry",
                 **({"tool": row["tool"]} if row["tool"] is not None else {})}
                for row in rows
            ]

    def get_request(self, request_id: str) -> dict:
        """Find the target library before the decision transaction checks status."""
        validate_non_blank_text(request_id, "request_id")
        with self._transaction() as db:
            request = _find_request(db, request_id)
            if request is None:
                raise error(codes.APPROVAL_EXPIRED, request_id=request_id)
            return dict(request)

    def assert_binding(self, library_id: str, session_id: str, binding_generation: int) -> None:
        with self._transaction() as db:
            library = _active_library(db, library_id)
            if (
                library is None or library["bound_session_id"] != session_id
                or library["binding_generation"] != binding_generation
            ):
                raise error(codes.SESSION_REBOUND, library_id=library_id)

    def list_libraries(self, query: str | None = None, online_sessions: Set[str] = frozenset()) -> list[dict]:
        if query is not None:
            validate_tool_args("list_libraries", {"query": query})
        with self._transaction() as db:
            rows = db.execute(
                """SELECT * FROM libraries WHERE status = 'active'
                   ORDER BY created_at, library_id"""
            )
            return [
                {
                    "library_id": row["library_id"], "library_name": row["library_name"],
                    "created_at": row["created_at"],
                    "binding_status": "unbound" if row["bound_session_id"] is None else "bound",
                    "session_liveness": _liveness(row["bound_session_id"], online_sessions),
                }
                for row in rows
                if query is None or query in row["library_id"] or query in (row["library_name"] or "")
            ]

    def list_pending_requests(self, online_sessions: Set[str] = frozenset()) -> list[dict]:
        with self._transaction() as db:
            rows = db.execute(
                """SELECT r.*, l.library_name, l.bound_session_id FROM bind_requests r
                   JOIN libraries l USING (library_id)
                   WHERE r.status = 'pending' AND l.status = 'active'
                     AND r.expected_binding_generation = l.binding_generation
                   ORDER BY r.created_at, r.request_id"""
            )
            return [
                {
                    **dict(row),
                    "session_liveness": _liveness(row["bound_session_id"], online_sessions),
                    "requester_liveness": _liveness(row["requester_session_id"], online_sessions),
                }
                for row in rows
            ]

    def begin_delete_library(self, library_id: str) -> dict:
        with self._transaction(write=True) as db:
            row = db.execute("SELECT * FROM libraries WHERE library_id = ?", (library_id,)).fetchone()
            if row is None:
                raise error(codes.LIBRARY_NOT_FOUND, library_id=library_id)
            if row["status"] == "active":
                db.execute(
                    """UPDATE libraries SET status = 'deleting', bound_session_id = NULL,
                       binding_generation = binding_generation + 1 WHERE library_id = ?""",
                    (library_id,),
                )
                _resolve_pending(db, "library_id", library_id, "expired")
                _audit(db, "admin", "delete_library", library_id=library_id, library_name=row["library_name"])
            return {"library_id": library_id, "status": "deleting"}

    def _finish_deletion(self, db: sqlite3.Connection, library_id: str) -> None:
        remove_db_files(self.library_path(library_id))
        db.execute("DELETE FROM libraries WHERE library_id = ? AND status = 'deleting'", (library_id,))

    def finalize_delete_library(self, library_id: str) -> dict:
        with self._transaction(write=True) as db:
            row = db.execute("SELECT status FROM libraries WHERE library_id = ?", (library_id,)).fetchone()
            if row is not None:
                if row["status"] != "deleting":
                    raise error(codes.INVALID_ARGUMENT, library_id=library_id, reason="library is active")
                self._finish_deletion(db, library_id)
            return {"library_id": library_id, "status": "deleted"}


LibraryRegistry = Registry
