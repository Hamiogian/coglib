"""Library reads, cognitive mutations, and object-tracked reference propagation."""

import base64
from collections import Counter, defaultdict
import hashlib
from hmac import compare_digest
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import errors as codes
from .contract import AUTO_REWRITE_NOTICE, REQUIREMENTS, RETAINED_FIELDS_NOTICE, error, validate_tool_args
from .store import append_audit, json_text, metadata, now, set_meta, transaction
from .tokens import canonical_args_json, extract_references, rewrite_references_single_pass, validate_entry_ip, validate_non_blank_text

_PROSE_FIELDS = tuple(REQUIREMENTS["reference_backpropagation"]["tokenizer"]["fields"])
_CONTENT_FIELDS = ("belief", "confidence", "explanation", "evidence_chain")
_FIELD_LIMITS = REQUIREMENTS["writing_and_family_rules"]["rewrite_length_preflight"]["limits_in_unicode_code_points"]
_CAPACITY = REQUIREMENTS["capacity_per_family"]
_DEFAULT_EXPANSION = REQUIREMENTS["max_expanded_families"]
_SEARCH_FIELDS = tuple(REQUIREMENTS["search_fields"])
_ASCII_CASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")

_ENTRY_ADDRESSES = """
WITH addressed AS (
    SELECT e.*, f.family_ip, f.topic_description, f.family_ip || '-' || e.entry_number AS entry_ip
    FROM entries e JOIN families f ON f.object_id = e.family_object_id
)
"""
_REFERENCE_SELECT = _ENTRY_ADDRESSES + """
SELECT downstream.entry_ip,
       CASE WHEN r.status = 'black' THEN r.pinned_target_ip ELSE upstream.entry_ip END AS target_ip,
       r.field, r.occurrences, r.status, r.downstream_object_id, r.upstream_object_id
FROM entry_references r
JOIN addressed downstream ON downstream.object_id = r.downstream_object_id
LEFT JOIN addressed upstream ON upstream.object_id = r.upstream_object_id
"""
_REVIEW_SELECT = _ENTRY_ADDRESSES + """
SELECT downstream.entry_ip,
       CASE WHEN p.level = 'black' THEN p.pinned_target_ip ELSE upstream.entry_ip END AS target_ip,
       p.event, p.level, r.field
FROM pending_reviews p
JOIN entry_references r USING (downstream_object_id, upstream_object_id)
JOIN addressed downstream ON downstream.object_id = p.downstream_object_id
LEFT JOIN addressed upstream ON upstream.object_id = p.upstream_object_id
"""


def _family(db: sqlite3.Connection, family_ip: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM families WHERE family_ip = ?", (family_ip,)).fetchone()
    if row is None:
        raise error(codes.FAMILY_NOT_FOUND, family_ip=family_ip)
    return row


def _entry_at(db: sqlite3.Connection, family_ip: str, number: int) -> sqlite3.Row | None:
    return db.execute(
        _ENTRY_ADDRESSES + "SELECT * FROM addressed WHERE family_ip = ? AND entry_number = ?",
        (family_ip, number),
    ).fetchone()


def _entry(db: sqlite3.Connection, entry_ip: str) -> sqlite3.Row:
    row = _entry_at(db, *validate_entry_ip(entry_ip))
    if row is None:
        raise error(codes.ENTRY_NOT_FOUND, entry_ip=entry_ip)
    return row


def _family_entries(db: sqlite3.Connection, family_id: str) -> list[sqlite3.Row]:
    return db.execute(
        _ENTRY_ADDRESSES + "SELECT * FROM addressed WHERE family_object_id = ? ORDER BY entry_number",
        (family_id,),
    ).fetchall()


def _touch_families(db: sqlite3.Connection, family_ids) -> None:
    ids = set(family_ids)
    if ids:
        db.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'last_used_seq'")
        db.executemany(
            """UPDATE families SET last_used_seq = (SELECT value FROM meta WHERE key = 'last_used_seq')
               WHERE object_id = ?""",
            [(family_id,) for family_id in ids],
        )


def _advance_content(db: sqlite3.Connection, family_ids) -> int:
    current = metadata(db)
    revision = current["revision"] + 1
    set_meta(db, "revision", revision)
    set_meta(db, "content_generation", current["content_generation"] + 1)
    _touch_families(db, family_ids)
    return revision


def _reviews(
    db: sqlite3.Connection, *, family_id: str | None = None, entry_id: str | None = None
) -> list[dict]:
    condition, params = "", ()
    if entry_id is not None:
        condition, params = "WHERE downstream.object_id = ?", (entry_id,)
    elif family_id is not None:
        condition, params = "WHERE downstream.family_object_id = ?", (family_id,)
    grouped = {}
    for row in db.execute(_REVIEW_SELECT + condition + " ORDER BY downstream.entry_ip, target_ip, r.field", params):
        key = (row["entry_ip"], row["target_ip"])
        if key not in grouped:
            grouped[key] = {
                "entry_ip": row["entry_ip"], "fields": [], "target_ip": row["target_ip"],
                "event": row["event"], "level": row["level"],
            }
        grouped[key]["fields"].append(row["field"])
    return list(grouped.values())


def _entry_summary(row: sqlite3.Row, pending_entries: set[str]) -> dict:
    return {
        "entry_ip": row["entry_ip"], "belief": row["belief"], "confidence": row["confidence"],
        "has_pending_reviews": row["entry_ip"] in pending_entries,
    }


def _index(db: sqlite3.Connection, expanded_families: list[str] | None = None) -> dict:
    reviews = _reviews(db)
    pending_entries = {review["entry_ip"] for review in reviews}
    families = db.execute(
        """SELECT f.*, COUNT(e.object_id) AS entry_count
           FROM families f LEFT JOIN entries e ON e.family_object_id = f.object_id
           GROUP BY f.object_id ORDER BY f.last_used_seq DESC, f.family_ip"""
    ).fetchall()
    expanded = (
        {row["family_ip"] for row in families[:_DEFAULT_EXPANSION]}
        if expanded_families is None else set(expanded_families)
    )
    results = []
    for family in families:
        info = {key: family[key] for key in ("family_ip", "topic_description", "entry_count")}
        if family["family_ip"] in expanded:
            info["entries"] = [
                _entry_summary(row, pending_entries) for row in _family_entries(db, family["object_id"])
            ]
        results.append(info)
    return {"families": results, "pending_reviews": reviews}


def _entry_detail(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    result = {field: row[field] for field in ("entry_ip", "family_ip", *_CONTENT_FIELDS)}
    entry_id = row["object_id"]
    for name, key in (
        ("outbound_references", "downstream_object_id"),
        ("inbound_references", "upstream_object_id"),
    ):
        result[name] = [
            {field: ref[field] for field in ("entry_ip", "target_ip", "field", "occurrences", "status")}
            for ref in db.execute(
                _REFERENCE_SELECT + f"WHERE r.{key} = ? ORDER BY downstream.entry_ip, target_ip, r.field",
                (entry_id,),
            )
        ]
    result["pending_reviews"] = _reviews(db, entry_id=entry_id)
    return result


def _encode_cursor(binding: list, offset: int) -> str:
    body = json_text([1, binding, offset]).encode("ascii")
    checked = hashlib.sha256(body).digest() + body
    return base64.urlsafe_b64encode(checked).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str, binding: list) -> int:
    try:
        checked = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        if base64.urlsafe_b64encode(checked).decode("ascii").rstrip("=") != cursor:
            raise ValueError
        checksum, body = checked[:32], checked[32:]
        if not compare_digest(checksum, hashlib.sha256(body).digest()):
            raise ValueError
        version, saved_binding, offset = json.loads(body)
        if (
            type(version) is not int or version != 1 or type(offset) is not int or offset < 1
            or not isinstance(saved_binding, list) or len(saved_binding) != 3
            or not isinstance(saved_binding[0], str) or not isinstance(saved_binding[1], list)
            or type(saved_binding[2]) is not int or saved_binding[2] < 0
        ):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise error(codes.INVALID_CURSOR) from None
    if saved_binding != binding:
        raise error(codes.STALE_CURSOR)
    return offset


def _search_match(row: sqlite3.Row, terms: list[str]) -> dict | None:
    found = set()
    matching_fields = []
    fragments = []
    for field in _SEARCH_FIELDS:
        text = row[field]
        normalized = text.translate(_ASCII_CASE)
        matches = {term: index for term in terms if (index := normalized.find(term)) != -1}
        if not matches:
            continue
        found.update(matches)
        matching_fields.append(field)
        if field in ("explanation", "evidence_chain"):
            windows = {(max(0, index - 35), max(0, index - 35) + 120) for index in matches.values()}
            for start, end in sorted(windows):
                fragment = ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
                fragments.append({"field": field, "text": fragment})
    if len(found) != len(terms):
        return None
    return {
        **{key: row[key] for key in ("entry_ip", "family_ip", "belief", "confidence")},
        "matched_fields": matching_fields, "fragments": fragments,
    }


def _black_ips(db: sqlite3.Connection, family_ip: str) -> set[str]:
    return {
        row[0] for row in db.execute(
            "SELECT DISTINCT pinned_target_ip FROM pending_reviews WHERE level = 'black' AND pinned_target_ip GLOB ?",
            (family_ip + "-*",),
        )
    }


def _is_locked(db: sqlite3.Connection, entry_ip: str) -> bool:
    return db.execute(
        "SELECT 1 FROM pending_reviews WHERE level = 'black' AND pinned_target_ip = ? LIMIT 1",
        (entry_ip,),
    ).fetchone() is not None


def _submitted_references(db: sqlite3.Connection, args: dict) -> dict:
    references = {}
    for field in _PROSE_FIELDS:
        if field not in args:
            continue
        counts = Counter(span.target_ip for span in extract_references(args[field]))
        refs = references[field] = []
        for target_ip, occurrences in counts.items():
            if target_ip == args["entry_ip"]:
                raise error(codes.SELF_REFERENCE, entry_ip=args["entry_ip"], target_ip=target_ip, field=field)
            family_ip, _, number = target_ip.rpartition("-")
            target = _entry_at(db, family_ip, int(number)) if len(number) <= 9 else None
            if target is None:
                raise error(codes.REFERENCE_NOT_FOUND, target_ip=target_ip, field=field)
            refs.append((target["object_id"], occurrences))
    return references


def _replace_submitted_references(db: sqlite3.Connection, entry_id: str, refs_by_field: dict) -> None:
    for field, references in refs_by_field.items():
        db.execute(
            "DELETE FROM entry_references WHERE downstream_object_id = ? AND field = ?",
            (entry_id, field),
        )
        db.executemany(
            """INSERT INTO entry_references
               (downstream_object_id, field, upstream_object_id, status, occurrences)
               VALUES (?, ?, ?, 'live', ?)""",
            [(entry_id, field, target, occurrences) for target, occurrences in references],
        )


def _write_reference_summary(db: sqlite3.Connection, entry_id: str) -> list[dict]:
    return [
        {field: row[field] for field in ("target_ip", "field", "occurrences", "status")}
        for row in db.execute(
            _REFERENCE_SELECT + "WHERE r.downstream_object_id = ? ORDER BY target_ip, r.field",
            (entry_id,),
        )
    ]


def _clear_updated_entry_reviews(db: sqlite3.Connection, entry_id: str) -> None:
    # Omitted fields keep their indexed occurrences, including black references.
    db.execute(
        """DELETE FROM pending_reviews AS p WHERE p.downstream_object_id = ?
           AND (p.level = 'grey' OR NOT EXISTS (
               SELECT 1 FROM entry_references AS r
               WHERE r.downstream_object_id = p.downstream_object_id
                 AND r.upstream_object_id = p.upstream_object_id AND r.status = 'black'
           ))""",
        (entry_id,),
    )


def _propagate(db: sqlite3.Connection, upstream_ids: set[str], *, deleted: bool) -> list[dict]:
    if not upstream_ids:
        return []
    marks = ",".join("?" for _ in upstream_ids)
    rows = db.execute(
        _REFERENCE_SELECT + f"""
        WHERE r.upstream_object_id IN ({marks}) AND r.status = 'live'
        ORDER BY downstream.entry_ip, target_ip, r.field""",
        tuple(upstream_ids),
    ).fetchall()
    event, level = ("deleted", "black") if deleted else ("updated", "grey")
    reviews = {}
    affected = []
    for row in rows:
        downstream = row["downstream_object_id"]
        upstream = row["upstream_object_id"]
        target_ip = row["target_ip"]
        co_deleted = deleted and downstream in upstream_ids
        affected.append({
            "entry_ip": row["entry_ip"], "target_ip": target_ip, "field": row["field"],
            "occurrences": row["occurrences"], "review_level": None if co_deleted else f"{level}_{event}",
        })
        if co_deleted:
            continue
        pinned_ip = target_ip if deleted else None
        reviews[downstream, upstream] = (event, level, pinned_ip)
        if deleted:
            db.execute(
                """UPDATE entry_references SET status = 'black', pinned_target_ip = ?
                   WHERE downstream_object_id = ? AND upstream_object_id = ? AND field = ?""",
                (pinned_ip, downstream, upstream, row["field"]),
            )
    stamp = now()
    db.executemany(
        """INSERT INTO pending_reviews VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(downstream_object_id, upstream_object_id) DO UPDATE SET
               event = excluded.event, level = excluded.level,
               pinned_target_ip = excluded.pinned_target_ip, updated_at = excluded.updated_at""",
        [(*pair, *review, stamp) for pair, review in reviews.items()],
    )
    return affected


def _delete_entries(db: sqlite3.Connection, entry_ids: set[str]) -> list[dict]:
    affected = _propagate(db, entry_ids, deleted=True)
    db.executemany("DELETE FROM entries WHERE object_id = ?", [(entry_id,) for entry_id in entry_ids])
    return affected


def _ack_review(db: sqlite3.Connection, entry: sqlite3.Row, target_ip: str | None) -> None:
    entry_id = entry["object_id"]
    if target_ip is None:
        changed = db.execute(
            "DELETE FROM pending_reviews WHERE downstream_object_id = ? AND level = 'grey'", (entry_id,)
        ).rowcount
        if not changed:
            raise error(codes.REVIEW_NOT_FOUND, entry_ip=entry["entry_ip"])
        return

    rows = db.execute(
        _ENTRY_ADDRESSES + """
        SELECT p.upstream_object_id, p.level FROM pending_reviews p
        LEFT JOIN addressed upstream ON upstream.object_id = p.upstream_object_id
        WHERE p.downstream_object_id = ?
          AND CASE WHEN p.level = 'black' THEN p.pinned_target_ip ELSE upstream.entry_ip END = ?
        """,
        (entry_id, target_ip),
    ).fetchone()
    if rows is None:
        raise error(codes.REVIEW_NOT_FOUND, entry_ip=entry["entry_ip"], target_ip=target_ip)
    if rows["level"] == "black":
        raise error(codes.CANNOT_ACK_BLACK_LINK, entry_ip=entry["entry_ip"], target_ip=target_ip)
    db.execute(
        "DELETE FROM pending_reviews WHERE downstream_object_id = ? AND upstream_object_id = ?",
        (entry_id, rows["upstream_object_id"]),
    )


def _insert_family(db: sqlite3.Connection, family_ip: str, topic: str) -> str:
    object_id, stamp = uuid4().hex, now()
    db.execute("INSERT INTO families VALUES (?, ?, ?, 0, ?, ?)", (object_id, family_ip, topic, stamp, stamp))
    return object_id


def _check_new_family(db: sqlite3.Connection, family_ip: str) -> None:
    if db.execute("SELECT 1 FROM families WHERE family_ip = ?", (family_ip,)).fetchone() is not None:
        raise error(codes.FAMILY_EXISTS, family_ip=family_ip)


def _preflight_destinations(
    db: sqlite3.Connection, destination: str, entries: list[sqlite3.Row],
    numbers: dict[str, int], new_family: bool,
) -> None:
    by_destination = defaultdict(list)
    moving_ids = {row["object_id"] for row in entries}
    for row in entries:
        by_destination[numbers[row["entry_ip"]]].append(row["entry_ip"])
    conflicts = []
    black_ips = _black_ips(db, destination)
    for number, sources in sorted(by_destination.items()):
        target_ip = f"{destination}-{number}"
        occupant = _entry_at(db, destination, number)
        for kind, blocked in (
            ("batch_duplicate", len(sources) > 1),
            ("occupied", occupant is not None and occupant["object_id"] not in moving_ids),
            ("black_locked", target_ip in black_ips),
        ):
            if blocked:
                conflicts.append({"kind": kind, "destination_ip": target_ip, "source_entry_ips": sources})
        black_ips.discard(target_ip)
    if new_family:
        conflicts.extend(
            {"kind": "black_locked", "destination_ip": ip, "source_entry_ips": []} for ip in sorted(black_ips)
        )
    if conflicts:
        raise error(codes.RELOCATION_CONFLICT, conflicts=conflicts)


def _plan_rewrites(db: sqlite3.Connection, mapping: dict, moved_ids: set[str]) -> tuple[list, list]:
    if not mapping:
        return [], []
    marks = ",".join("?" for _ in mapping)
    original = db.execute(
        _ENTRY_ADDRESSES + f"""
        SELECT downstream.*, r.field, r.upstream_object_id
        FROM entry_references r JOIN addressed downstream ON downstream.object_id = r.downstream_object_id
        WHERE r.status = 'live' AND r.upstream_object_id IN ({marks})
        ORDER BY downstream.entry_ip, r.field""",
        tuple(mapping),
    )
    fields = {}
    for row in original:
        key = (row["object_id"], row["field"])
        if key not in fields:
            fields[key] = (row, {})
        old_ip, new_ip = mapping[row["upstream_object_id"]]
        fields[key][1][old_ip] = new_ip

    rewrites, notices, violations = [], [], []
    for (object_id, field), (row, ip_map) in fields.items():
        rewritten, counts = rewrite_references_single_pass(row[field], ip_map)
        if not counts:
            continue
        resulting_length = len(rewritten)
        if resulting_length > _FIELD_LIMITS[field]:
            violations.append({"entry_ip": row["entry_ip"], "field": field, "resulting_length": resulting_length})
        rewrites.append((object_id, field, rewritten))
        if object_id not in moved_ids:
            notices.extend(
                {
                    "entry_ip": row["entry_ip"], "field": field, "from_ip": old_ip,
                    "to_ip": ip_map[old_ip], "occurrences": count,
                }
                for old_ip, count in counts.items()
            )
    if violations:
        raise error(codes.REWRITE_EXCEEDS_LIMIT, violations=violations)
    return rewrites, notices


def _relocate(db: sqlite3.Connection, args: dict) -> tuple[dict, set[str], bool]:
    action = args["action"]
    new_family = action in ("rename", "split")
    destination = args["new_family_ip" if new_family else "target_family_ip"]
    if action == "move_entry":
        moving = [_entry(db, args["entry_ip"])]
        source = _family(db, moving[0]["family_ip"])
        overrides = (
            {args["entry_ip"]: args["target_entry_number"]} if "target_entry_number" in args else {}
        )
    else:
        source = _family(db, args["family_ip"])
        if source["family_ip"] == destination:
            raise error(codes.INVALID_RELOCATION, family_ip=destination, action=action)
        source_entries = _family_entries(db, source["object_id"])
        overrides = args.get("entry_number_map", {})
        allowed = set(args["entry_ips"]) if action == "split" else {row["entry_ip"] for row in source_entries}
        if extra := sorted(overrides.keys() - allowed):
            raise error(codes.INVALID_RELOCATION, entry_ips=extra)
        if action == "split":
            for ip in args["entry_ips"]:
                if validate_entry_ip(ip)[0] != source["family_ip"]:
                    raise error(codes.INVALID_RELOCATION, entry_ip=ip, family_ip=source["family_ip"])
            if missing := sorted(allowed - {row["entry_ip"] for row in source_entries}):
                raise error(codes.ENTRY_NOT_FOUND, entry_ip=missing[0])
        moving = [row for row in source_entries if row["entry_ip"] in allowed]

    source_id = source["object_id"]
    numbers = {
        row["entry_ip"]: overrides.get(row["entry_ip"], row["entry_number"])
        for row in moving
    }
    moved_ids = {row["object_id"] for row in moving}
    target_id = source_id if action == "rename" else None
    if new_family:
        _check_new_family(db, destination)
        count = len(moving)
    else:
        target_id = _family(db, destination)["object_id"]
        existing = _family_entries(db, target_id)
        count = len(moving) + sum(row["object_id"] not in moved_ids for row in existing)
    _preflight_destinations(db, destination, moving, numbers, new_family)
    if count > _CAPACITY:
        raise error(codes.FAMILY_FULL, family_ip=destination)

    mapping = {}
    for row in moving:
        old_ip = row["entry_ip"]
        new_ip = f"{destination}-{numbers[old_ip]}"
        if old_ip != new_ip:
            mapping[row["object_id"]] = (old_ip, new_ip)
    result = {"address_mappings": [{"from": old, "to": new} for old, new in mapping.values()]}
    if action == "move_entry" and not mapping:
        return result, set(), False

    rewrites, notices = _plan_rewrites(db, mapping, moved_ids)
    stamp = now()
    if action == "rename":
        db.execute(
            "UPDATE families SET family_ip = ?, updated_at = ? WHERE object_id = ?",
            (destination, stamp, source_id),
        )
    else:
        if action == "split":
            target_id = _insert_family(db, destination, args["topic_description"])
        db.executemany(
            "UPDATE entries SET family_object_id = ?, entry_number = ?, updated_at = ? WHERE object_id = ?",
            [(target_id, numbers[row["entry_ip"]], stamp, row["object_id"]) for row in moving],
        )
        if action == "merge":
            db.execute("DELETE FROM families WHERE object_id = ?", (source_id,))

    for object_id, field, rewritten in rewrites:
        db.execute(f"UPDATE entries SET {field} = ?, updated_at = ? WHERE object_id = ?", (rewritten, stamp, object_id))
    if notices:
        result["auto_rewritten_references"] = notices
        result["auto_rewrite_notice"] = AUTO_REWRITE_NOTICE
    return result, {target_id} if action == "merge" else {source_id, target_id}, True


class LibraryEngine:
    def __init__(self, db_path: Path, library_id: str):
        self.db_path = Path(db_path)
        self.library_id = library_id

    def view_index(self, expanded_families: list[str] | None = None) -> dict:
        args = {} if expanded_families is None else {"expanded_families": expanded_families}
        validate_tool_args("view_index", args)
        with transaction(self.db_path) as db:
            return _index(db, expanded_families)

    def query_family(self, family_ip: str) -> dict:
        validate_tool_args("query_family", {"family_ip": family_ip})
        with transaction(self.db_path, write=True) as db:
            family = _family(db, family_ip)
            family_id = family["object_id"]
            reviews = _reviews(db, family_id=family_id)
            pending_entries = {review["entry_ip"] for review in reviews}
            entries = [_entry_summary(row, pending_entries) for row in _family_entries(db, family_id)]
            _touch_families(db, [family_id])
            return {
                "family_ip": family_ip, "topic_description": family["topic_description"],
                "entry_count": len(entries), "entries": entries, "pending_reviews": reviews,
            }

    def query_entry(self, entry_ip: str) -> dict:
        validate_tool_args("query_entry", {"entry_ip": entry_ip})
        with transaction(self.db_path, write=True) as db:
            row = _entry(db, entry_ip)
            result = _entry_detail(db, row)
            _touch_families(db, [row["family_object_id"]])
            return result

    def search_entries(
        self, query: str, mode: str = "literal", family_ip: str | None = None,
        entry_ip: str | None = None, cursor: str | None = None, limit: int = 5,
    ) -> dict:
        args = {
            "query": query, "mode": mode, "limit": limit,
            **{key: value for key, value in (("family_ip", family_ip), ("entry_ip", entry_ip), ("cursor", cursor))
               if value is not None},
        }
        validate_tool_args("search_entries", args)
        normalized = query.translate(_ASCII_CASE)
        terms = [normalized] if mode == "literal" else sorted(set(normalized.split()))
        query_binding = [mode, terms, family_ip, entry_ip, limit]
        constraints, params = [], []
        if family_ip is not None:
            constraints.append("family_ip = ?")
            params.append(family_ip)
        if entry_ip is not None:
            constraints.append("entry_ip = ?")
            params.append(entry_ip)
        where = " WHERE " + " AND ".join(constraints) if constraints else ""
        with transaction(self.db_path) as db:
            generation = int(db.execute("SELECT value FROM meta WHERE key = 'content_generation'").fetchone()[0])
            binding = [self.library_id, query_binding, generation]
            offset = _decode_cursor(cursor, binding) if cursor is not None else 0
            rows = db.execute(
                _ENTRY_ADDRESSES + "SELECT * FROM addressed" + where + " ORDER BY family_ip, entry_number",
                params,
            )
            results = []
            skipped = 0
            for row in rows:
                match = _search_match(row, terms)
                if match is None:
                    continue
                if skipped < offset:
                    skipped += 1
                    continue
                if len(results) == limit:
                    return {"results": results, "cursor": _encode_cursor(binding, offset + limit)}
                results.append(match)
            return {"results": results, "cursor": None}

    def _mutate(self, tool: str, args: dict, actor: str, apply) -> dict:
        validate_tool_args(tool, args)
        validate_non_blank_text(actor, "actor")
        request_id = args.get("request_id")
        with transaction(self.db_path, write=True) as db:
            previous = None
            if request_id is not None:
                canonical = canonical_args_json(tool, args)
                previous = db.execute(
                    "SELECT * FROM idempotency_records WHERE request_id = ?", (request_id,)
                ).fetchone()
                if previous is not None and (previous["tool"] != tool or previous["canonical_args"] != canonical):
                    raise error(codes.IDEMPOTENCY_CONFLICT, request_id=request_id)
            if previous is None:
                receipt, audit = apply(db, args)
                if audit:
                    append_audit(db, actor, tool, args["action"], receipt)
                if request_id is not None:
                    db.execute(
                        "INSERT INTO idempotency_records VALUES (?, ?, ?, ?, ?)",
                        (request_id, tool, canonical, json_text(receipt), now()),
                    )
            else:
                receipt = json.loads(previous["base_receipt_json"])
            if reminder := _reviews(db):
                receipt["pending_reviews_reminder"] = reminder
            return receipt

    def write_entry(self, action: str | None = None, entry_ip: str | None = None, *, actor: str = "ai", **fields) -> dict:
        args = {"action": action, "entry_ip": entry_ip, **fields}
        return self._mutate("write_entry", args, actor, self._write_entry)

    def _write_entry(self, db: sqlite3.Connection, args: dict) -> tuple[dict, bool]:
        action = args["action"]
        entry_ip = args["entry_ip"]
        revision = metadata(db)["revision"]
        result = {"entry_ip": entry_ip, "status": action, "revision": revision}
        if action == "create":
            family_ip, number = validate_entry_ip(entry_ip)
            family_id = _family(db, family_ip)["object_id"]
            if len(_family_entries(db, family_id)) >= _CAPACITY:
                raise error(codes.FAMILY_FULL, family_ip=family_ip)
            if _entry_at(db, family_ip, number) is not None:
                raise error(codes.ADDRESS_OCCUPIED, entry_ip=entry_ip)
            if _is_locked(db, entry_ip):
                raise error(codes.BLACK_IP_LOCKED, entry_ip=entry_ip)

            references = _submitted_references(db, args)
            stamp, entry_id = now(), uuid4().hex
            db.execute(
                "INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (entry_id, family_id, number, *(args[field] for field in _CONTENT_FIELDS), stamp, stamp),
            )
            _replace_submitted_references(db, entry_id, references)
            result.update(
                revision=_advance_content(db, [family_id]),
                field_lengths={field: len(args[field]) for field in _PROSE_FIELDS},
                references=_write_reference_summary(db, entry_id), affected_references=[],
            )
            return result, True

        entry = _entry(db, entry_ip)
        entry_id = entry["object_id"]
        family_id = entry["family_object_id"]
        if action == "delete":
            result["affected_references"] = _delete_entries(db, {entry_id})
            result["revision"] = _advance_content(db, [family_id])
            return result, True
        if action == "ack_review":
            _ack_review(db, entry, args.get("target_ip"))
            return result, True

        references = _submitted_references(db, args)
        changes = {field: args[field] for field in _CONTENT_FIELDS if field in args and args[field] != entry[field]}
        affected = []
        if changes:
            assignments = ", ".join(f"{field} = ?" for field in changes)
            db.execute(
                f"UPDATE entries SET {assignments}, updated_at = ? WHERE object_id = ?",
                (*changes.values(), now(), entry_id),
            )
            _replace_submitted_references(db, entry_id, references)
            _clear_updated_entry_reviews(db, entry_id)
            affected = _propagate(db, {entry_id}, deleted=False)
            result["revision"] = _advance_content(db, [family_id])
            if "belief" in changes:
                retained = [field for field in ("explanation", "evidence_chain") if field not in args]
                if retained:
                    result["retained_fields"] = retained
                    result["retained_fields_notice"] = (
                        RETAINED_FIELDS_NOTICE
                        if len(retained) == 2 and len(changes) == 1
                        else f"本次修改了 belief，原有 {' 与 '.join(retained)} 已原样保留，请确认其与新信条仍一致。"
                    )
        result.update(
            field_lengths={field: len(args.get(field, entry[field])) for field in _PROSE_FIELDS},
            references=_write_reference_summary(db, entry_id), affected_references=affected,
        )
        return result, bool(changes)

    def manage_family(self, action: str | None = None, *, actor: str = "ai", **fields) -> dict:
        return self._mutate("manage_family", {"action": action, **fields}, actor, self._manage_family)

    def _manage_family(self, db: sqlite3.Connection, args: dict) -> tuple[dict, bool]:
        action = args["action"]
        result = {"action": action, "revision": metadata(db)["revision"]}
        if action == "create":
            ip = args["family_ip"]
            _check_new_family(db, ip)
            if locked := _black_ips(db, ip):
                raise error(codes.BLACK_IP_LOCKED, family_ip=ip, locked_ips=sorted(locked))
            families = {_insert_family(db, ip, args["topic_description"])}
        elif action == "update_topic":
            family = _family(db, args["family_ip"])
            if args["topic_description"] == family["topic_description"]:
                return result, False
            family_id = family["object_id"]
            db.execute(
                "UPDATE families SET topic_description = ?, updated_at = ? WHERE object_id = ?",
                (args["topic_description"], now(), family_id),
            )
            families = {family_id}
        elif action == "delete":
            family = _family(db, args["family_ip"])
            family_id = family["object_id"]
            entries = _family_entries(db, family_id)
            if entries and not args.get("cascade", False):
                raise error(codes.FAMILY_NOT_EMPTY, family_ip=args["family_ip"])
            result["affected_references"] = _delete_entries(db, {row["object_id"] for row in entries})
            db.execute("DELETE FROM families WHERE object_id = ?", (family_id,))
            families = set()
        else:
            details, families, changed = _relocate(db, args)
            result.update(details)
            if not changed:
                return result, False
        result["revision"] = _advance_content(db, families)
        return result, True

    def get_current_pending_reviews_reminder(self) -> list[dict]:
        with transaction(self.db_path) as db:
            return _reviews(db)

    def admin_inspect(self) -> dict:
        with transaction(self.db_path) as db:
            return {**metadata(db), **_index(db)}

    def admin_entry(self, entry_ip: str) -> dict:
        validate_tool_args("query_entry", {"entry_ip": entry_ip})
        with transaction(self.db_path) as db:
            return _entry_detail(db, _entry(db, entry_ip))

    def admin_search(
        self, query: str, mode: str = "literal", family_ip: str | None = None,
        entry_ip: str | None = None, cursor: str | None = None, limit: int = 5,
    ) -> dict:
        return self.search_entries(query, mode=mode, family_ip=family_ip, entry_ip=entry_ip, cursor=cursor, limit=limit)

    def admin_log(self, limit: int = 50) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 2**63 - 1:
            raise error(codes.INVALID_ARGUMENT, field="limit")
        with transaction(self.db_path) as db:
            rows = db.execute("SELECT * FROM audit_log ORDER BY seq DESC LIMIT ?", (limit,))
            return [
                {"seq": row["seq"], "timestamp": row["timestamp"], "actor": row["actor"],
                 "tool": row["tool"], "action": row["action"], "summary": json.loads(row["summary_json"])}
                for row in rows
            ]
