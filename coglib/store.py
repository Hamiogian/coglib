"""SQLite connections, durable library creation, and online backup and restore."""

from contextlib import closing, contextmanager
import ctypes
from datetime import UTC, datetime
import errno
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
from threading import Lock, RLock
from weakref import WeakValueDictionary

from .contract import STORAGE_ERROR_REASONS, error
from .errors import IDEMPOTENCY_CONFLICT, INVALID_ARGUMENT, STORAGE_ERROR
from .tokens import canonical_args_json

SCHEMA_VERSION = "2.2.0"
_V1_SCHEMA_VERSIONS = frozenset({"1.0.1", "1.1.0", "1.2.0"})
_CURSOR_SCHEMA = """CREATE TABLE IF NOT EXISTS cursors(
    token TEXT NOT NULL UNIQUE, body TEXT NOT NULL UNIQUE, created_seq INTEGER PRIMARY KEY
)"""

# Storage keeps its v1 vocabulary (families, family_ip, topic_description); the contract maps it to concepts.
_RELATIONS_SCHEMA = (
    """CREATE TABLE concept_relations(
    a_object_id TEXT NOT NULL REFERENCES families(object_id) ON DELETE CASCADE,
    b_object_id TEXT NOT NULL REFERENCES families(object_id) ON DELETE CASCADE,
    created_revision INTEGER NOT NULL,
    PRIMARY KEY(a_object_id, b_object_id), CHECK(a_object_id < b_object_id)
)""",
    "CREATE INDEX idx_relation_b ON concept_relations(b_object_id)",
)
_BOARD_SCHEMA = (
    """CREATE TABLE diary_pages(
        page INTEGER PRIMARY KEY, text TEXT NOT NULL, opened_at TEXT NOT NULL, closed_at TEXT,
        was_over_trigger INTEGER NOT NULL DEFAULT 0 CHECK(was_over_trigger IN (0, 1))
    )""",
    "CREATE UNIQUE INDEX idx_diary_open ON diary_pages((1)) WHERE closed_at IS NULL",
    """CREATE TABLE diary_log(
        page INTEGER NOT NULL REFERENCES diary_pages(page), seq INTEGER NOT NULL, tool TEXT NOT NULL,
        text TEXT, old_text TEXT, new_text TEXT, at TEXT NOT NULL, session_id TEXT NOT NULL,
        PRIMARY KEY(page, seq),
        CHECK((tool = 'write_diary' AND text IS NOT NULL AND old_text IS NULL AND new_text IS NULL)
           OR (tool = 'edit_diary' AND text IS NULL AND old_text IS NOT NULL AND new_text IS NOT NULL))
    )""",
    """CREATE TABLE diary_page_changes(
        page INTEGER NOT NULL REFERENCES diary_pages(page), entry_ip TEXT NOT NULL, PRIMARY KEY(page, entry_ip)
    )""",
    """CREATE TABLE goal(
        id INTEGER PRIMARY KEY CHECK(id = 1), text TEXT NOT NULL, set_at TEXT NOT NULL
    )""",
)

_LIBRARY_SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE families(
    object_id TEXT PRIMARY KEY, family_ip TEXT UNIQUE NOT NULL,
    topic_description TEXT NOT NULL, last_used_seq INTEGER NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, name TEXT NOT NULL
);
CREATE TABLE entries(
    object_id TEXT PRIMARY KEY,
    family_object_id TEXT NOT NULL REFERENCES families(object_id),
    entry_number INTEGER NOT NULL, belief TEXT NOT NULL, confidence TEXT NOT NULL,
    explanation TEXT NOT NULL, evidence_chain TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(family_object_id, entry_number)
);
CREATE TABLE entry_references(
    downstream_object_id TEXT NOT NULL REFERENCES entries(object_id) ON DELETE CASCADE,
    field TEXT NOT NULL, upstream_object_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('live','black')),
    pinned_target_ip TEXT, occurrences INTEGER NOT NULL,
    PRIMARY KEY(downstream_object_id, field, upstream_object_id)
);
CREATE INDEX idx_reference_upstream ON entry_references(upstream_object_id, status);
CREATE TABLE pending_reviews(
    downstream_object_id TEXT NOT NULL REFERENCES entries(object_id) ON DELETE CASCADE,
    upstream_object_id TEXT NOT NULL,
    event TEXT NOT NULL CHECK(event IN ('updated','deleted')),
    level TEXT NOT NULL CHECK(level IN ('grey','black')),
    pinned_target_ip TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY(downstream_object_id, upstream_object_id)
);
CREATE INDEX idx_black_ip ON pending_reviews(pinned_target_ip) WHERE level = 'black';
CREATE TABLE audit_log(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, actor TEXT NOT NULL,
    tool TEXT NOT NULL, action TEXT NOT NULL, summary_json TEXT NOT NULL
);
CREATE TABLE idempotency_records(
    request_id TEXT PRIMARY KEY, tool TEXT NOT NULL, canonical_args TEXT NOT NULL,
    base_receipt_json TEXT NOT NULL, created_at TEXT NOT NULL
);
""" + "".join(statement + ";\n" for statement in _RELATIONS_SCHEMA)
_V1_LIBRARY_COLUMNS = {
    "meta": "key value",
    "families": "object_id family_ip topic_description last_used_seq created_at updated_at",
    "entries": "object_id family_object_id entry_number belief confidence explanation evidence_chain created_at updated_at",
    "entry_references": "downstream_object_id field upstream_object_id status pinned_target_ip occurrences",
    "pending_reviews": "downstream_object_id upstream_object_id event level pinned_target_ip updated_at",
    "audit_log": "seq timestamp actor tool action summary_json",
    "idempotency_records": "request_id tool canonical_args base_receipt_json created_at",
}
_V2_LIBRARY_COLUMNS = {
    **_V1_LIBRARY_COLUMNS,
    "families": _V1_LIBRARY_COLUMNS["families"] + " name",
    "concept_relations": "a_object_id b_object_id created_revision",
}
_BOARD_COLUMNS = {
    "diary_pages": "page text opened_at closed_at was_over_trigger",
    "diary_log": "page seq tool text old_text new_text at session_id",
    "diary_page_changes": "page entry_ip",
    "goal": "id text set_at",
}
_V1_CONFIDENCE = {"高": "high", "中": "medium", "低": "low"}

_connection_locks = WeakValueDictionary()
_connection_locks_guard = Lock()
_wal_unsupported = (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_READONLY)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def fsync_path(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class _Connection(sqlite3.Connection):
    def close(self):
        # Serialize the first read and last close while selecting a WAL read mode.
        with self._path_lock:
            try:
                super().close()
            finally:
                if self._cold_read:
                    self._cold_read = False
                    self._path_lock.release()


def _connect(path: Path, lock, options: str = "") -> _Connection:
    db = sqlite3.connect(path.as_uri() + options, uri=True, isolation_level=None, factory=_Connection)
    db._path_lock = lock
    db._cold_read = False
    db.row_factory = sqlite3.Row
    return db


def _readonly_connection(path: Path, lock) -> sqlite3.Connection:
    wal_path = path.with_name(path.name + "-wal")
    shm_path = path.with_name(path.name + "-shm")
    if wal_path.exists() and not shm_path.exists():
        # Recover a WAL left without its index in a private copy.
        with tempfile.TemporaryDirectory(prefix="coglib-read-") as directory:
            copy = Path(directory) / path.name
            shutil.copyfile(path, copy)
            shutil.copyfile(wal_path, copy.with_name(wal_path.name))
            with closing(sqlite3.connect(copy)) as recovered:
                _checkpoint(recovered)
            db = _connect(copy, lock, "?mode=ro&immutable=1")
            try:
                db.execute("PRAGMA schema_version").fetchone()
            except BaseException:
                db.close()
                raise
            return db

    with path.open("rb") as source:
        header = source.read(20)
    if header[18:20] == b"\x02\x02" and not wal_path.exists():
        # SQLite otherwise creates WAL sidecars during the first read of a clean database.
        db = _connect(path, lock, "?mode=ro&immutable=1")
        lock.acquire()
        db._cold_read = True
        return db

    db = _connect(path, lock, "?mode=ro")
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA schema_version").fetchone()
    except BaseException:
        db.close()
        raise
    return db


def _write_settings(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA busy_timeout=5000")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")


def _probe_wal_writer(db: sqlite3.Connection) -> None:
    # A busy writer lock also confirms that the WAL shared-memory index is usable.
    db.execute("PRAGMA busy_timeout=0")
    try:
        db.execute("BEGIN IMMEDIATE")
        db.rollback()
    except sqlite3.Error as exc:
        if (exc.sqlite_errorcode & 0xff) != sqlite3.SQLITE_BUSY:
            raise
    finally:
        db.execute("PRAGMA busy_timeout=5000")


def open_db(path: Path, readonly: bool = False, *, rollback_journal: bool = False) -> sqlite3.Connection:
    """Open a SQLite connection owned and closed by the caller."""
    path = Path(path).resolve()
    with _connection_locks_guard:
        lock = _connection_locks.get(path)
        if lock is None:
            lock = _connection_locks[path] = RLock()

    with lock:
        if readonly:
            return _readonly_connection(path, lock)
        db = _connect(path, lock)
        try:
            _write_settings(db)
            if rollback_journal:
                _require_delete_journal(db, "main")
                return db
            try:
                if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal":
                    _probe_wal_writer(db)
                    return db
            except sqlite3.Error as exc:
                if (exc.sqlite_errorcode & 0xff) not in _wal_unsupported:
                    raise
                db.close()
                db = _connect(path, lock)
                # Recover a WAL without filesystem shared memory on this connection.
                db.execute("PRAGMA locking_mode=EXCLUSIVE")
                _write_settings(db)
            _require_delete_journal(db, "main")
            db.execute("PRAGMA locking_mode=NORMAL")
            db.execute("BEGIN IMMEDIATE")
            db.rollback()
            return db
        except BaseException:
            db.close()
            raise


def _require_delete_journal(db: sqlite3.Connection, schema: str) -> None:
    if db.execute(f"PRAGMA {schema}.journal_mode=DELETE").fetchone()[0] != "delete":
        raise error(STORAGE_ERROR, reason=STORAGE_ERROR_REASONS["delete_journaling"])


@contextmanager
def transaction(path: Path, *, write: bool = False, create: bool = False, attach: Path | None = None):
    """Own a SQLite transaction, optionally attaching a second DB for an atomic write."""
    try:
        if write and not create and not Path(path).is_file():
            raise FileNotFoundError(path)
        with closing(open_db(path, readonly=not write, rollback_journal=attach is not None)) as db:
            if attach is not None:
                # SQLite uses a super-journal for cross-file commits in rollback journal mode.
                db.execute("ATTACH DATABASE ? AS attached", (attach.resolve().as_uri() + "?mode=rw",))
                _require_delete_journal(db, "attached")
                db.execute("PRAGMA attached.synchronous=FULL")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN DEFERRED")
            with db:
                yield db
    except (OSError, sqlite3.Error) as exc:
        raise error(STORAGE_ERROR, reason=str(exc)) from exc


def append_audit(db: sqlite3.Connection, actor: str, tool: str, action: str, summary: dict) -> None:
    db.execute(
        "INSERT INTO audit_log(timestamp, actor, tool, action, summary_json) VALUES (?, ?, ?, ?, ?)",
        (now(), actor, tool, action, json_text(summary)),
    )


def metadata(db: sqlite3.Connection) -> dict:
    values = dict(db.execute("SELECT key, value FROM meta"))
    values["diary_revision"] = int(values["diary_revision"]) if values["schema_version"] == SCHEMA_VERSION else 0
    values["focus_revision"] = int(values.get("focus_revision", 0))
    for field in ("revision", "content_generation", "last_used_seq"):
        values[field] = int(values[field])
    values["library_name"] = values["library_name"] or None
    return values


def set_meta(db: sqlite3.Connection, key: str, value: int | str | None) -> None:
    db.execute("UPDATE meta SET value = ? WHERE key = ?", ("" if value is None else str(value), key))


def request_receipt(db: sqlite3.Connection, tool: str, args: dict) -> dict | None:
    request_id = args.get("request_id")
    if request_id is None:
        return None
    previous = db.execute("SELECT * FROM idempotency_records WHERE request_id = ?", (request_id,)).fetchone()
    if previous is None:
        return None
    if previous["tool"] != tool or previous["canonical_args"] != canonical_args_json(tool, args):
        raise error(IDEMPOTENCY_CONFLICT, request_id=request_id)
    return json.loads(previous["base_receipt_json"])


def record_request(db: sqlite3.Connection, tool: str, args: dict, receipt: dict) -> None:
    if (request_id := args.get("request_id")) is not None:
        db.execute(
            "INSERT INTO idempotency_records VALUES (?, ?, ?, ?, ?)",
            (request_id, tool, canonical_args_json(tool, args), json_text(receipt), now()),
        )


def _checkpoint(db: sqlite3.Connection) -> None:
    busy, _, _ = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy:
        raise error(STORAGE_ERROR, reason=STORAGE_ERROR_REASONS["checkpoint_database"])


def remove_db_files(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)
    fsync_path(path.parent)


def _init_focus(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE focus(
        position INTEGER PRIMARY KEY CHECK(position BETWEEN 0 AND 9),
        concept_ip TEXT NOT NULL UNIQUE REFERENCES families(family_ip) ON UPDATE CASCADE ON DELETE CASCADE
    )""")
    db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('focus_revision', '0')")


def _init_boards(db: sqlite3.Connection) -> None:
    for statement in _BOARD_SCHEMA:
        db.execute(statement)
    db.execute("INSERT INTO diary_pages(page, text, opened_at) VALUES (1, '', ?)", (now(),))
    db.execute("INSERT INTO meta(key, value) VALUES ('diary_revision', '0')")
    _init_focus(db)


def init_library_db(db_path: Path, library_id: str, library_name: str | None) -> None:
    db_path = Path(db_path)
    try:
        os.close(os.open(db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        try:
            with closing(open_db(db_path)) as db:
                db.executescript("BEGIN IMMEDIATE;\n" + _LIBRARY_SCHEMA)
                with db:
                    _init_boards(db)
                    db.execute(_CURSOR_SCHEMA)
                    db.executemany(
                        "INSERT INTO meta (key, value) VALUES (?, ?)",
                        {
                            "library_id": library_id, "library_name": library_name or "",
                            "revision": "0", "content_generation": "0", "last_used_seq": "0",
                            "schema_version": SCHEMA_VERSION,
                        }.items(),
                    )
                _checkpoint(db)
            fsync_path(db_path)
            fsync_path(db_path.parent)
        except BaseException:
            remove_db_files(db_path)
            raise
    except (OSError, sqlite3.Error) as exc:
        raise error(STORAGE_ERROR, reason=str(exc)) from exc


@contextmanager
def _temporary_database(directory: Path, prefix: str):
    fd, filename = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=".db")
    os.close(fd)
    path = Path(filename)
    try:
        yield path
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)


def _publish_snapshot(staged_path: Path, dst_path: Path) -> None:
    try:
        os.link(staged_path, dst_path)
    except OSError as exc:
        if exc.errno not in (errno.EXDEV, errno.EOPNOTSUPP, errno.ENOSYS, errno.EPERM, errno.EMLINK):
            raise
        # Linux renameat2 can publish atomically on filesystems that disallow hardlinks.
        libc = ctypes.CDLL(None, use_errno=True)
        rename = getattr(libc, "renameat2", None)
        if rename is None:
            raise
        at_fdcwd, rename_noreplace = -100, 1
        if rename(at_fdcwd, os.fsencode(staged_path), at_fdcwd, os.fsencode(dst_path), rename_noreplace):
            failure = ctypes.get_errno()
            raise OSError(failure, os.strerror(failure), dst_path) from exc


def backup_sqlite_db(src_path: Path, dst_path: Path) -> Path:
    src_path, dst_path = Path(src_path), Path(dst_path)
    exists_reason = f"snapshot destination already exists: {dst_path}"
    if os.path.lexists(dst_path):
        raise error(INVALID_ARGUMENT, field="path", reason=exists_reason)
    try:
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        with _temporary_database(dst_path.parent, ".snapshot-") as staged_path:
            with closing(open_db(src_path, readonly=True)) as source:
                with closing(sqlite3.connect(staged_path, isolation_level=None)) as staged:
                    staged.execute("PRAGMA synchronous=FULL")
                    source.backup(staged)
                    staged.execute("PRAGMA journal_mode=DELETE")
            fsync_path(staged_path)
            try:
                _publish_snapshot(staged_path, dst_path)
            except FileExistsError as exc:
                raise error(INVALID_ARGUMENT, field="path", reason=exists_reason) from exc
        fsync_path(dst_path.parent)
    except (OSError, sqlite3.Error) as exc:
        raise error(STORAGE_ERROR, reason=str(exc)) from exc
    return dst_path


def _migrate_v1(db: sqlite3.Connection) -> None:
    """Migrate a 1.x library to the 2.0 schema inside the caller's write transaction."""
    db.execute("ALTER TABLE families ADD COLUMN name TEXT NOT NULL DEFAULT ''")
    db.execute("UPDATE families SET name = family_ip")
    for statement in _RELATIONS_SCHEMA:
        db.execute(statement)
    db.executemany("UPDATE entries SET confidence = ? WHERE confidence = ?",
                   [(new, old) for old, new in _V1_CONFIDENCE.items()])
    current = metadata(db)
    set_meta(db, "content_generation", current["content_generation"] + 1)


def _migrate_schema(db: sqlite3.Connection, version: str) -> None:
    if version in _V1_SCHEMA_VERSIONS:
        _migrate_v1(db)
    if version != SCHEMA_VERSION:
        _init_boards(db)
        set_meta(db, "schema_version", SCHEMA_VERSION)
    elif not _has_table(db, "focus"):
        _init_focus(db)
    db.execute(_CURSOR_SCHEMA)


def library_schema_version(path: Path) -> str:
    with transaction(path) as db:
        return metadata(db)["schema_version"]


def _has_pre_board_v2_schema(version: str) -> bool:
    return version == "2.0.0" or (isinstance(version, str) and re.fullmatch(r"2\.1\.[0-9]+", version) is not None)


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_schema WHERE name = ? AND type = 'table'", (name,)).fetchone() is not None


def _schema_is_current(db: sqlite3.Connection, version: str) -> bool:
    return version == SCHEMA_VERSION and _has_table(db, "cursors") and _has_table(db, "focus")


def migrate_library_db(path: Path, backup_path: Path, actor: str = "system") -> dict | None:
    """Back up and migrate a live library; return None when it is already current."""
    path = Path(path)
    with transaction(path) as db:
        version = metadata(db)["schema_version"]
        if _schema_is_current(db, version):
            return None
    if version != SCHEMA_VERSION and version not in _V1_SCHEMA_VERSIONS and not _has_pre_board_v2_schema(version):
        raise error(STORAGE_ERROR, reason=f"unsupported library schema_version {version}")
    backup_sqlite_db(path, backup_path)
    with transaction(path, write=True) as db:
        version = metadata(db)["schema_version"]
        if _schema_is_current(db, version):
            return None
        _migrate_schema(db, version)
        summary = {"from": version, "to": SCHEMA_VERSION, "backup": str(backup_path)}
        append_audit(db, actor, "migrate", "schema_migration", summary)
    return summary


def _validate_snapshot_layout(db: sqlite3.Connection, version: str) -> None:
    current = _V2_LIBRARY_COLUMNS | _BOARD_COLUMNS
    if version == SCHEMA_VERSION:
        # Restore adds these tables to early 2.2.0 snapshots that predate them.
        for table, columns in (("cursors", "token body created_seq"), ("focus", "position concept_ip")):
            if _has_table(db, table):
                current[table] = columns
        expected = current
    elif _has_pre_board_v2_schema(version):
        expected = _V2_LIBRARY_COLUMNS
    elif version in _V1_SCHEMA_VERSIONS:
        expected = _V1_LIBRARY_COLUMNS
    else:
        raise error(STORAGE_ERROR, reason="invalid coglib snapshot metadata")
    for table in current:
        found = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
        if found != expected.get(table, "").split():
            raise error(STORAGE_ERROR, reason="invalid coglib snapshot schema")
    if version == SCHEMA_VERSION:
        count = db.execute("SELECT COUNT(*) FROM diary_pages WHERE closed_at IS NULL").fetchone()[0]
        if count != 1:
            raise error(STORAGE_ERROR, reason="invalid coglib snapshot schema")


def _validate_snapshot(db: sqlite3.Connection) -> dict:
    if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise error(STORAGE_ERROR, reason="invalid coglib snapshot")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise error(STORAGE_ERROR, reason="snapshot failed foreign key validation")
    saved = metadata(db)
    _validate_snapshot_layout(db, saved["schema_version"])
    if (
        not saved["library_id"]
        or (saved["library_name"] is not None and not isinstance(saved["library_name"], str))
        or any(saved[key] < 0 for key in ("revision", "content_generation", "last_used_seq", "diary_revision",
                                           "focus_revision"))
    ):
        raise error(STORAGE_ERROR, reason="invalid coglib snapshot metadata")
    return saved


def restore_library_db(live_db_path: Path, snapshot_path: Path, actor: str = "admin") -> dict:
    """Restore under the caller's drained, exclusive per-library gate."""
    live_db_path, snapshot_path = Path(live_db_path), Path(snapshot_path)
    try:
        if not live_db_path.is_file() or not snapshot_path.is_file() or live_db_path.samefile(snapshot_path):
            raise error(STORAGE_ERROR, reason="restore requires a separate snapshot and an existing library")
        with _temporary_database(live_db_path.parent, ".restore-") as stage_path:
            with closing(sqlite3.connect(stage_path, isolation_level=None)) as staged:
                staged.row_factory = sqlite3.Row
                staged.execute("PRAGMA synchronous=FULL")
                with closing(open_db(snapshot_path, readonly=True)) as snapshot:
                    snapshot.backup(staged)
                staged.execute("PRAGMA journal_mode=DELETE")
                saved = _validate_snapshot(staged)

                with closing(open_db(live_db_path)) as live:
                    live.execute("BEGIN DEFERRED")
                    with live:
                        current = metadata(live)
                        if saved["library_id"] != current["library_id"]:
                            raise error(STORAGE_ERROR, reason="snapshot belongs to a different library")
                        audit_rows = live.execute("SELECT * FROM audit_log ORDER BY seq").fetchall()
                        idempotency_rows = live.execute("SELECT * FROM idempotency_records").fetchall()
                        audit_sequence = live.execute(
                            "SELECT seq FROM sqlite_sequence WHERE name = 'audit_log'"
                        ).fetchone()

                    result = {
                        "library_id": current["library_id"], "revision": saved["revision"],
                        "content_generation": current["content_generation"] + 1,
                    }
                    staged.execute("PRAGMA foreign_keys=ON")
                    staged.execute("BEGIN IMMEDIATE")
                    with staged:
                        _migrate_schema(staged, saved["schema_version"])
                        staged.execute("DELETE FROM audit_log")
                        staged.execute("DELETE FROM sqlite_sequence WHERE name = 'audit_log'")
                        if audit_sequence is not None:
                            staged.execute(
                                "INSERT INTO sqlite_sequence(name, seq) VALUES ('audit_log', ?)",
                                (audit_sequence[0],),
                            )
                        staged.executemany("INSERT INTO audit_log VALUES (?, ?, ?, ?, ?, ?)", audit_rows)
                        staged.execute("DELETE FROM idempotency_records")
                        staged.executemany(
                            "INSERT INTO idempotency_records VALUES (?, ?, ?, ?, ?)", idempotency_rows
                        )
                        set_meta(staged, "library_name", current["library_name"])
                        set_meta(staged, "content_generation", result["content_generation"])
                        append_audit(staged, actor, "restore", "restore", result)
                    staged.backup(live)
                    live.commit()
                    _checkpoint(live)
            fsync_path(live_db_path)
            return result
    except (OSError, sqlite3.Error, KeyError, ValueError) as exc:
        raise error(STORAGE_ERROR, reason=str(exc)) from exc
