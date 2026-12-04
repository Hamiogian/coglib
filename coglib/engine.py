"""Library reads, cognitive mutations, and object-tracked reference propagation."""

import base64
from collections import Counter, defaultdict
from functools import cache
import hashlib
import json
from os.path import commonprefix
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import errors as codes
from .contract import (
    AUTO_REWRITE_NOTICE, CONCEPT_CAPACITY, DEFAULT_DIARY_THRESHOLDS, INVALID_ARGUMENT_REASONS,
    RECEIPT_HINTS, REQUIREMENTS, RETAINED_FIELDS_NOTICE, error, format_kb, validate_diary_thresholds, validate_tool_args,
)
from .store import append_audit, json_text, metadata, now, record_request, request_receipt, set_meta, transaction
from .tokens import (
    extract_bare_mentions, extract_references, rewrite_references_single_pass, validate_entry_ip,
    validate_non_blank_text,
)

_PROSE_FIELDS = tuple(REQUIREMENTS["reference_backpropagation"]["tokenizer"]["fields"])
_CONTENT_FIELDS = ("belief", "confidence", "explanation", "evidence_chain")
_FIELD_LIMITS = REQUIREMENTS["writing_and_concept_rules"]["rewrite_length_preflight"]["limits_in_unicode_code_points"]
_DEFAULT_EXPANSION = REQUIREMENTS["max_expanded_concepts"]
_SEARCH_FIELDS = tuple(REQUIREMENTS["search_fields"])
_ASCII_CASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_CURSOR_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_CROCKFORD = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567", _CURSOR_ALPHABET)
DEFAULT_PART_BYTES = 8192
MIN_PART_BYTES = 2048
WRITE_REVIEW_GROUP_LIMIT = 5

ENTRY_ACTIONS = {
    "create_entry": "create", "update_entry": "update", "delete_entry": "delete",
    "consolidate_entries": "consolidate", "ack_review": "ack_review",
}
CONCEPT_ACTIONS = {
    "create_concept": "create", "update_concept": "update", "readdress_concept": "readdress",
    "delete_concept": "delete", "move_entry": "move_entry", "differentiate_concept": "differentiate",
    "merge_concept": "merge", "relate_concepts": "relate", "unrelate_concepts": "unrelate",
}
BOARD_WRITES = {"write_diary", "edit_diary", "close_diary", "set_goal", "set_focus"}
WRITE_ACTIONS = ENTRY_ACTIONS | CONCEPT_ACTIONS | {name: name for name in BOARD_WRITES}

_ENTRY_ADDRESSES = """
WITH addressed AS (
    SELECT e.*, f.family_ip AS concept_ip, f.name, f.topic_description AS understanding,
           f.family_ip || '-' || e.entry_number AS entry_ip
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


_CONCEPT_SELECT = """SELECT object_id, family_ip AS concept_ip, name, topic_description AS understanding
FROM families"""


def _nearby_distance(left: str, right: str, limit: int = 3) -> int:
    """Levenshtein distance, capped once a match within the limit is impossible."""
    outside = limit + 1
    if abs(len(left) - len(right)) > limit:
        return outside
    previous = {j: j for j in range(min(len(right), limit) + 1)}
    for i, char in enumerate(left, 1):
        current = {0: i} if i <= limit else {}
        for j in range(max(1, i - limit), min(len(right), i + limit) + 1):
            current[j] = min(previous.get(j, outside) + 1, current.get(j - 1, outside) + 1,
                             previous.get(j - 1, outside) + (char != right[j - 1]))
        if min(current.values()) > limit:
            return outside
        previous = current
    return min(previous[len(right)], outside)


def _concept(db: sqlite3.Connection, concept_ip: str) -> sqlite3.Row:
    row = db.execute(_CONCEPT_SELECT + " WHERE family_ip = ?", (concept_ip,)).fetchone()
    if row is None:
        matches = []
        for (ip,) in db.execute("SELECT family_ip FROM families"):
            prefix = len(commonprefix((concept_ip, ip)))
            distance = _nearby_distance(concept_ip[prefix:], ip[prefix:])
            if prefix >= 3 or distance <= 3:
                matches.append((-prefix if prefix >= 3 else 0, distance, ip))
        similar = [ip for _, _, ip in sorted(matches)[:3]]
        raise error(codes.CONCEPT_NOT_FOUND, concept_ip=concept_ip, **({"similar": similar} if similar else {}))
    return row


def _related(db: sqlite3.Connection, concept_id: str) -> list[dict]:
    rows = db.execute(
        """SELECT f.family_ip AS concept_ip, f.name FROM concept_relations r
           JOIN families f ON f.object_id = CASE WHEN r.a_object_id = ? THEN r.b_object_id ELSE r.a_object_id END
           WHERE r.a_object_id = ? OR r.b_object_id = ? ORDER BY f.family_ip""",
        (concept_id, concept_id, concept_id),
    )
    return [{"concept_ip": row["concept_ip"], "name": row["name"]} for row in rows]


def _concept_views(db: sqlite3.Connection, concept_ids, *, with_entry_count: bool = False) -> list[dict]:
    """The concepts a result touches, each with its related concepts (the focal-concept rule)."""
    views = []
    for concept_id in dict.fromkeys(concept_ids):
        row = db.execute(_CONCEPT_SELECT + " WHERE object_id = ?", (concept_id,)).fetchone()
        if row is not None:
            view = {
                "concept_ip": row["concept_ip"], "name": row["name"], "related_concepts": _related(db, concept_id),
            }
            if with_entry_count:
                view["entry_count"] = db.execute(
                    "SELECT COUNT(*) FROM entries WHERE family_object_id = ?", (concept_id,),
                ).fetchone()[0]
            views.append(view)
    return views


def _link(db: sqlite3.Connection, first_id: str, second_id: str, revision: int) -> bool:
    if first_id == second_id:
        return False
    return db.execute(
        "INSERT OR IGNORE INTO concept_relations VALUES (?, ?, ?)", (*sorted((first_id, second_id)), revision)
    ).rowcount == 1


def _transfer_links(db: sqlite3.Connection, source_id: str, target_id: str, revision: int) -> None:
    neighbours = db.execute(
        """SELECT CASE WHEN a_object_id = ? THEN b_object_id ELSE a_object_id END FROM concept_relations
           WHERE a_object_id = ? OR b_object_id = ?""",
        (source_id, source_id, source_id),
    ).fetchall()
    for (neighbour,) in neighbours:
        _link(db, target_id, neighbour, revision)


def _duplicate_names(db: sqlite3.Connection, name: str, concept_id: str) -> list[str]:
    return [
        row[0] for row in db.execute(
            "SELECT family_ip FROM families WHERE name = ? AND object_id != ? ORDER BY family_ip", (name, concept_id)
        )
    ]


def _note_duplicate_name(db: sqlite3.Connection, result: dict, name: str, concept_id: str) -> None:
    if duplicates := _duplicate_names(db, name, concept_id):
        result["duplicate_name_concept_ips"] = duplicates
        result.setdefault("hints", []).append(RECEIPT_HINTS["duplicate_concept_name"])


def _entry_at(db: sqlite3.Connection, concept_ip: str, number: int) -> sqlite3.Row | None:
    return db.execute(
        _ENTRY_ADDRESSES + "SELECT * FROM addressed WHERE concept_ip = ? AND entry_number = ?",
        (concept_ip, number),
    ).fetchone()


def _entry(db: sqlite3.Connection, entry_ip: str) -> sqlite3.Row:
    row = _entry_at(db, *validate_entry_ip(entry_ip))
    if row is None:
        raise error(codes.ENTRY_NOT_FOUND, entry_ip=entry_ip)
    return row


def _concept_entries(db: sqlite3.Connection, concept_id: str) -> list[sqlite3.Row]:
    return db.execute(
        _ENTRY_ADDRESSES + "SELECT * FROM addressed WHERE family_object_id = ? ORDER BY entry_number",
        (concept_id,),
    ).fetchall()


def _touch_concepts(db: sqlite3.Connection, concept_ids) -> None:
    ids = set(concept_ids)
    if ids:
        db.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'last_used_seq'")
        db.executemany(
            """UPDATE families SET last_used_seq = (SELECT value FROM meta WHERE key = 'last_used_seq')
               WHERE object_id = ?""",
            [(concept_id,) for concept_id in ids],
        )


def _advance_content(db: sqlite3.Connection, concept_ids) -> int:
    current = metadata(db)
    revision = current["revision"] + 1
    set_meta(db, "revision", revision)
    set_meta(db, "content_generation", current["content_generation"] + 1)
    _touch_concepts(db, concept_ids)
    return revision


def _citation_excerpts(text: str, target_ip: str) -> list[str]:
    windows = []
    for span in extract_references(text):
        if span.target_ip != target_ip:
            continue
        start, end = max(0, span.start - 80), min(len(text), span.end + 80)
        if (before := text.rfind("\n", start, span.start)) >= 0:
            start = before + 1
        if (after := text.find("\n", span.end, end)) >= 0:
            end = after
        if windows and start < windows[-1][1]:
            windows[-1] = (windows[-1][0], max(end, windows[-1][1]))
        elif len(windows) == 2:
            break
        else:
            windows.append((start, end))
    return [("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
            for start, end in windows]


def _add_review_context(
    db: sqlite3.Connection, reviews: list[dict], context_pairs: set[tuple[str, str]] | None,
) -> None:
    @cache
    def entry(ip: str) -> sqlite3.Row:
        return _entry(db, ip)

    counts = Counter()
    for review in reviews:
        entry_ip, target_ip = review["entry_ip"], review["target_ip"]
        if context_pairs is not None:
            group = review["level"], target_ip
            if (entry_ip, target_ip) not in context_pairs or counts[group] >= WRITE_REVIEW_GROUP_LIMIT:
                continue
            counts[group] += 1
        downstream = entry(entry_ip)
        upstream = entry(target_ip) if review["level"] == "grey" else None
        review.update(
            downstream_belief=downstream["belief"], downstream_confidence=downstream["confidence"],
            upstream_belief=upstream["belief"] if upstream is not None else None,
            upstream_confidence=upstream["confidence"] if upstream is not None else None,
            citations=[{"field": field, "excerpt": excerpt}
                       for field in ("explanation", "evidence_chain") if field in review["fields"]
                       for excerpt in _citation_excerpts(downstream[field], target_ip)],
        )


def _reviews(
    db: sqlite3.Connection, *, concept_id: str | None = None, entry_id: str | None = None,
    include_context: bool = False, context_pairs: set[tuple[str, str]] | None = None,
) -> list[dict]:
    condition, params = "", ()
    if entry_id is not None:
        condition, params = "WHERE downstream.object_id = ?", (entry_id,)
    elif concept_id is not None:
        condition, params = "WHERE downstream.family_object_id = ?", (concept_id,)
    grouped = {}
    for row in db.execute(_REVIEW_SELECT + condition + " ORDER BY downstream.entry_ip, target_ip, r.field", params):
        key = (row["entry_ip"], row["target_ip"])
        if key not in grouped:
            grouped[key] = {
                "entry_ip": row["entry_ip"], "fields": [], "target_ip": row["target_ip"],
                "event": row["event"], "level": row["level"],
            }
        grouped[key]["fields"].append(row["field"])
    reviews = list(grouped.values())
    if include_context:
        _add_review_context(db, reviews, context_pairs)
    return reviews


def _entry_summary(row: sqlite3.Row, pending_entries: set[str]) -> dict:
    return {
        "entry_ip": row["entry_ip"], "belief": row["belief"], "confidence": row["confidence"],
        "has_pending_reviews": row["entry_ip"] in pending_entries,
    }


def _focus(db: sqlite3.Connection) -> list[str]:
    return [ip for (ip,) in db.execute("SELECT concept_ip FROM focus ORDER BY position")]


def _index(db: sqlite3.Connection, focus: list[str], expanded_concepts: list[str] | None = None) -> dict:
    reviews = _reviews(db)
    pending_entries = {review["entry_ip"] for review in reviews}
    concepts = db.execute(
        """SELECT f.object_id, f.family_ip AS concept_ip, f.name, f.topic_description AS understanding,
                  COUNT(e.object_id) AS entry_count
           FROM families f LEFT JOIN entries e ON e.family_object_id = f.object_id
           GROUP BY f.object_id ORDER BY f.last_used_seq DESC, f.family_ip"""
    ).fetchall()
    first = focus if expanded_concepts is None else expanded_concepts
    if first:
        priority = {ip: position for position, ip in enumerate(first)}
        # Stable sort keeps the other concepts in usage order, including the IP tie-break.
        concepts.sort(key=lambda row: priority.get(row["concept_ip"], len(priority)))
    expanded = (
        {row["concept_ip"] for row in concepts[:_DEFAULT_EXPANSION]}
        if expanded_concepts is None else set(expanded_concepts)
    )
    results = []
    for concept in concepts:
        info = {key: concept[key] for key in ("concept_ip", "name", "understanding", "entry_count")}
        if concept["concept_ip"] in expanded:
            info["related_concepts"] = _related(db, concept["object_id"])
            info["entries"] = [
                _entry_summary(row, pending_entries) for row in _concept_entries(db, concept["object_id"])
            ]
        results.append(info)
    return {"concepts": results, "pending_reviews": reviews}


def _entry_detail(db: sqlite3.Connection, row: sqlite3.Row) -> dict:
    result = {field: row[field] for field in ("entry_ip", "concept_ip", *_CONTENT_FIELDS)}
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
    live_outbound = {ref["target_ip"] for ref in result["outbound_references"] if ref["status"] == "live"}
    _, missing = _bare_mentions(db, row["entry_ip"], {f: row[f] for f in _PROSE_FIELDS}, live_outbound)
    if missing:
        result["missing_mentions"] = missing
    result["concepts"] = _concept_views(db, [row["family_object_id"]])
    result["pending_reviews"] = _reviews(db, entry_id=entry_id)
    return result


def _encode_cursor(db: sqlite3.Connection, kind: str, binding: list, offset: int) -> str:
    body = json_text([1, binding, offset])
    digest = hashlib.sha256(json_text([kind, binding, offset]).encode("ascii")).digest()
    token = ""
    while True:
        token += base64.b32encode(digest)[:10].decode("ascii").translate(_CROCKFORD)
        if db.execute("INSERT OR IGNORE INTO cursors(token, body) VALUES (?, ?)", (token, body)).rowcount:
            db.execute("""DELETE FROM cursors WHERE created_seq IN (
                              SELECT created_seq FROM cursors ORDER BY created_seq DESC LIMIT -1 OFFSET 256
                          )""")
            return token
        # Reuse the saved token even if its original, colliding prefix has since been pruned.
        saved = db.execute("SELECT token FROM cursors WHERE body = ?", (body,)).fetchone()
        if saved is not None:
            return saved[0]
        digest = hashlib.sha256(digest).digest()


def _unpack_cursor(db: sqlite3.Connection, cursor: str) -> tuple[list, int]:
    token = cursor.strip()
    if len(token) >= 2 and token[0] in ("'", '"') and token[-1] == token[0]:
        token = token[1:-1].strip()
    if not token.isascii():
        raise error(codes.INVALID_CURSOR)
    token = token.upper()
    if not token or len(token) % 10 or any(c not in _CURSOR_ALPHABET for c in token):
        raise error(codes.INVALID_CURSOR)
    row = db.execute("SELECT body FROM cursors WHERE token = ?", (token,)).fetchone()
    if row is None:
        raise error(codes.INVALID_CURSOR)
    try:
        version, saved_binding, offset = json.loads(row[0])
        if (
            type(version) is not int or version != 1 or type(offset) is not int or offset < 1
            or not isinstance(saved_binding, list) or len(saved_binding) != 3
            or not isinstance(saved_binding[0], str) or not isinstance(saved_binding[1], list)
            or type(saved_binding[2]) is not int or saved_binding[2] < 0
        ):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise error(codes.INVALID_CURSOR) from None
    return saved_binding, offset


def _decode_cursor(db: sqlite3.Connection, cursor: str, binding: list) -> int:
    saved, offset = _unpack_cursor(db, cursor)
    if saved != binding:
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
        **{key: row[key] for key in ("entry_ip", "concept_ip", "belief", "confidence")},
        "matched_fields": matching_fields, "fragments": fragments,
    }


def _black_ips(db: sqlite3.Connection, concept_ip: str) -> set[str]:
    return {
        row[0] for row in db.execute(
            "SELECT DISTINCT pinned_target_ip FROM pending_reviews WHERE level = 'black' AND pinned_target_ip GLOB ?",
            (concept_ip + "-*",),
        )
    }


def _is_locked(db: sqlite3.Connection, entry_ip: str) -> bool:
    return db.execute(
        "SELECT 1 FROM pending_reviews WHERE level = 'black' AND pinned_target_ip = ? LIMIT 1",
        (entry_ip,),
    ).fetchone() is not None


def _submitted_references(db: sqlite3.Connection, args: dict, *, forbidden_ips: set[str] | None = None) -> dict:
    disallowed = {args["entry_ip"]} if forbidden_ips is None else forbidden_ips
    references = {}
    for field in _PROSE_FIELDS:
        if field not in args:
            continue
        counts = Counter(span.target_ip for span in extract_references(args[field]))
        refs = references[field] = []
        for target_ip, occurrences in counts.items():
            if target_ip in disallowed:
                raise error(codes.SELF_REFERENCE, entry_ip=args["entry_ip"], target_ip=target_ip, field=field)
            concept_ip, _, number = target_ip.rpartition("-")
            target = _entry_at(db, concept_ip, int(number)) if len(number) <= 9 else None
            if target is None:
                raise error(codes.REFERENCE_NOT_FOUND, target_ip=target_ip, field=field)
            refs.append((target["object_id"], occurrences))
    return references


def _bare_mentions(
    db: sqlite3.Connection,
    entry_ip: str,
    fields: dict,
    linked_ips: set[str],
    *,
    exclude_ips: set[str] | frozenset[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    unlinked: list[str] = []
    missing: list[str] = []
    seen = {entry_ip, *linked_ips, *exclude_ips}
    live_concepts: set[str] | None = None
    for field in _PROSE_FIELDS:
        if field not in fields:
            continue
        for span in extract_bare_mentions(fields[field]):
            target_ip = span.target_ip
            if target_ip in seen:
                continue
            concept_ip, _, number = target_ip.rpartition("-")
            if len(number) > 9:
                continue
            if _entry_at(db, concept_ip, int(number)) is not None:
                unlinked.append(target_ip)
                seen.add(target_ip)
            else:
                if live_concepts is None:
                    live_concepts = {r[0] for r in db.execute("SELECT family_ip FROM families")}
                if concept_ip in live_concepts:
                    missing.append(target_ip)
                    seen.add(target_ip)
    return unlinked, missing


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


def _ack_review_target(db: sqlite3.Connection, entry: sqlite3.Row, target_ip: str | None) -> str | None:
    entry_id = entry["object_id"]
    if target_ip is None:
        pending = db.execute(
            "SELECT 1 FROM pending_reviews WHERE downstream_object_id = ? AND level = 'grey' LIMIT 1", (entry_id,)
        ).fetchone()
        if pending is None:
            raise error(codes.REVIEW_NOT_FOUND, entry_ip=entry["entry_ip"])
        return None

    row = db.execute(
        _ENTRY_ADDRESSES + """
        SELECT p.upstream_object_id, p.level FROM pending_reviews p
        LEFT JOIN addressed upstream ON upstream.object_id = p.upstream_object_id
        WHERE p.downstream_object_id = ?
          AND CASE WHEN p.level = 'black' THEN p.pinned_target_ip ELSE upstream.entry_ip END = ?
        """,
        (entry_id, target_ip),
    ).fetchone()
    if row is None:
        raise error(codes.REVIEW_NOT_FOUND, entry_ip=entry["entry_ip"], target_ip=target_ip)
    if row["level"] == "black":
        raise error(codes.CANNOT_ACK_BLACK_LINK, entry_ip=entry["entry_ip"], target_ip=target_ip)
    return row["upstream_object_id"]


def _insert_concept(db: sqlite3.Connection, concept_ip: str, name: str, understanding: str) -> str:
    object_id, stamp = uuid4().hex, now()
    db.execute(
        "INSERT INTO families VALUES (?, ?, ?, 0, ?, ?, ?)", (object_id, concept_ip, understanding, stamp, stamp, name)
    )
    return object_id


def _check_new_concept(db: sqlite3.Connection, concept_ip: str) -> None:
    if db.execute("SELECT 1 FROM families WHERE family_ip = ?", (concept_ip,)).fetchone() is not None:
        raise error(codes.CONCEPT_EXISTS, concept_ip=concept_ip)


def _preflight_destinations(
    db: sqlite3.Connection, destination: str, entries: list[sqlite3.Row],
    numbers: dict[str, int], new_concept: bool,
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
    if new_concept:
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


def _relocate(db: sqlite3.Connection, args: dict, revision: int) -> tuple[dict, set[str], list[str], bool]:
    """Move entries between addresses; return (details, touched ids, focal ids, changed)."""
    action = args["action"]
    new_concept = action in ("readdress", "differentiate")
    destination = args["new_concept_ip" if new_concept else "target_concept_ip"]
    if action == "move_entry":
        moving = [_entry(db, args["entry_ip"])]
        source = _concept(db, moving[0]["concept_ip"])
        overrides = (
            {args["entry_ip"]: args["target_entry_number"]} if "target_entry_number" in args else {}
        )
    else:
        source = _concept(db, args["concept_ip"])
        if source["concept_ip"] == destination:
            raise error(codes.INVALID_RELOCATION, concept_ip=destination, action=action)
        source_entries = _concept_entries(db, source["object_id"])
        overrides = args.get("entry_number_map", {})
        allowed = (
            set(args["entry_ips"]) if action == "differentiate" else {row["entry_ip"] for row in source_entries}
        )
        if extra := sorted(overrides.keys() - allowed):
            raise error(codes.INVALID_RELOCATION, entry_ips=extra)
        if action == "differentiate":
            for ip in args["entry_ips"]:
                if validate_entry_ip(ip)[0] != source["concept_ip"]:
                    raise error(codes.INVALID_RELOCATION, entry_ip=ip, concept_ip=source["concept_ip"])
            if missing := sorted(allowed - {row["entry_ip"] for row in source_entries}):
                raise error(codes.ENTRY_NOT_FOUND, entry_ip=missing[0])
        moving = [row for row in source_entries if row["entry_ip"] in allowed]

    source_id = source["object_id"]
    numbers = {
        row["entry_ip"]: overrides.get(row["entry_ip"], row["entry_number"])
        for row in moving
    }
    moved_ids = {row["object_id"] for row in moving}
    target_id = source_id if action == "readdress" else None
    entry_count = 0
    projected_count = len(moving)
    if new_concept:
        _check_new_concept(db, destination)
    else:
        target_id = _concept(db, destination)["object_id"]
        existing = _concept_entries(db, target_id)
        entry_count = len(existing)
        projected_count += sum(row["object_id"] not in moved_ids for row in existing)
    _preflight_destinations(db, destination, moving, numbers, new_concept)
    if projected_count > CONCEPT_CAPACITY:
        raise error(codes.CONCEPT_FULL, concept_ip=destination)

    mapping = {}
    for row in moving:
        old_ip = row["entry_ip"]
        new_ip = f"{destination}-{numbers[old_ip]}"
        if old_ip != new_ip:
            mapping[row["object_id"]] = (old_ip, new_ip)
    result = {"address_mappings": [{"from": old, "to": new} for old, new in mapping.values()]}
    if action == "move_entry" and not mapping:
        return result, set(), [target_id], False

    rewrites, notices = _plan_rewrites(db, mapping, moved_ids)
    stamp = now()
    if action == "readdress":
        db.execute(
            "UPDATE families SET family_ip = ?, updated_at = ? WHERE object_id = ?",
            (destination, stamp, source_id),
        )
    else:
        if action == "differentiate":
            target_id = _insert_concept(db, destination, args["name"], args["understanding"])
            _link(db, source_id, target_id, revision)
        db.executemany(
            "UPDATE entries SET family_object_id = ?, entry_number = ?, updated_at = ? WHERE object_id = ?",
            [(target_id, numbers[row["entry_ip"]], stamp, row["object_id"]) for row in moving],
        )
        if action == "merge":
            _transfer_links(db, source_id, target_id, revision)
            # If the target already has a position, deleting the source cascades to its focus row.
            db.execute("UPDATE OR IGNORE focus SET concept_ip = ? WHERE concept_ip = ?",
                       (destination, source["concept_ip"]))
            db.execute("DELETE FROM families WHERE object_id = ?", (source_id,))

    for object_id, field, rewritten in rewrites:
        db.execute(f"UPDATE entries SET {field} = ?, updated_at = ? WHERE object_id = ?", (rewritten, stamp, object_id))
    if notices:
        result["auto_rewritten_references"] = notices
        result["auto_rewrite_notice"] = AUTO_REWRITE_NOTICE
    focal = {
        "readdress": [source_id], "move_entry": [target_id], "merge": [target_id],
        "differentiate": [source_id, target_id],
    }[action]
    touched = {target_id} if action == "merge" else {source_id, target_id}
    return result, touched, focal, True


def _retained_notice(retained: list[str], changes: dict) -> str:
    if len(retained) == 1:
        return RECEIPT_HINTS["retained_field"].format(field=retained[0])
    if len(changes) == 1:
        return RETAINED_FIELDS_NOTICE
    return RECEIPT_HINTS["retained_fields"].format(first=retained[0], second=retained[1])


def _current_page(db: sqlite3.Connection) -> sqlite3.Row:
    return db.execute("SELECT page, text, was_over_trigger FROM diary_pages WHERE closed_at IS NULL").fetchone()


class LibraryEngine:
    def __init__(self, db_path: Path, library_id: str, *,
                 trigger_bytes: int = DEFAULT_DIARY_THRESHOLDS["trigger_bytes"],
                 buffer_bytes: int = DEFAULT_DIARY_THRESHOLDS["buffer_bytes"],
                 fallback_bytes: int = DEFAULT_DIARY_THRESHOLDS["fallback_bytes"],
                 seen_entry_ids: set[str] | None = None):
        validate_diary_thresholds(trigger_bytes, buffer_bytes, fallback_bytes)
        self.db_path = Path(db_path)
        self.library_id = library_id
        self.trigger_bytes = trigger_bytes
        self.limit_bytes = trigger_bytes + buffer_bytes
        self.fallback_bytes = fallback_bytes
        self.seen_entry_ids = seen_entry_ids

    def _diary_sizes(self, size: int) -> dict:
        return {"size_bytes": size, "trigger_bytes": self.trigger_bytes,
                "limit_bytes": self.limit_bytes, "fallback_bytes": self.fallback_bytes}

    def _boards(self, db: sqlite3.Connection, page: sqlite3.Row | None = None) -> dict:
        goal = db.execute("SELECT text FROM goal WHERE id = 1").fetchone()
        text = (page if page is not None else _current_page(db))["text"]
        return {
            "goal": goal["text"] if goal else None,
            "diary": {"text": text, **self._diary_sizes(len(text.encode("utf-8")))},
            "focus": _focus(db),
        }

    def view_index(self, expanded_concepts: list[str] | None = None, cursor: str | None = None,
                   part: int | None = None, *, part_bytes: int = DEFAULT_PART_BYTES) -> dict:
        from .render import index_parts

        args = {} if expanded_concepts is None else {"expanded_concepts": expanded_concepts}
        if cursor is not None:
            args["cursor"] = cursor
        explicit_part = part is not None
        if explicit_part:
            args["part"] = part
        validate_tool_args("view_index", args)
        if type(part_bytes) is not int or part_bytes < MIN_PART_BYTES:
            raise error(codes.INVALID_ARGUMENT, field="part_bytes",
                        reason=INVALID_ARGUMENT_REASONS["below_minimum"].format(minimum=MIN_PART_BYTES))
        with transaction(self.db_path, write=not explicit_part) as db:
            identity = metadata(db)
            page = _current_page(db)
            library = {"library_id": identity["library_id"], "library_name": identity["library_name"]}
            generation = identity["content_generation"]
            page_binding = ["view_index", page["page"], identity["diary_revision"]]
            if cursor is not None:
                saved, cursor_part = _unpack_cursor(db, cursor)
                saved_library, choices, saved_generation = saved
                if choices[:1] != ["view_index"]:
                    raise error(codes.STALE_CURSOR)
                if len(choices) != 5:
                    raise error(codes.INVALID_CURSOR)
                _, saved_page, saved_revision, expanded_concepts, saved_digest = choices
                if type(saved_page) is not int or type(saved_revision) is not int or not isinstance(saved_digest, str):
                    raise error(codes.INVALID_CURSOR)
                if expanded_concepts is not None and (not isinstance(expanded_concepts, list)
                        or not all(isinstance(ip, str) for ip in expanded_concepts)):
                    raise error(codes.INVALID_CURSOR)
                if (saved_library != identity["library_id"] or saved_generation != generation
                        or choices[:3] != page_binding):
                    raise error(codes.STALE_CURSOR)
            boards = self._boards(db, page)
            result = {**library, **boards, **_index(db, boards["focus"], expanded_concepts)}
            parts = index_parts(result, part_bytes)
            if cursor is None:
                target_part = 1
                if self.seen_entry_ids is not None:
                    self.seen_entry_ids.clear()
                if len(parts) == 1:
                    return result

            expanded = [concept["concept_ip"] for concept in result["concepts"] if "entries" in concept]
            # Bind the effective expansion and rendered boundaries, even when resuming a default selection.
            digest = hashlib.sha256(json_text([identity["focus_revision"], expanded]).encode("ascii"))
            for body in parts:
                digest.update(hashlib.sha256(body.encode("utf-8")).digest())
            view_digest = digest.hexdigest()
            if cursor is not None:
                if view_digest != saved_digest or not 2 <= cursor_part <= len(parts):
                    raise error(codes.STALE_CURSOR)
                if explicit_part:
                    if part > len(parts):
                        raise error(codes.INVALID_ARGUMENT, field="arguments.part",
                                    reason=INVALID_ARGUMENT_REASONS["part_out_of_range"].format(total=len(parts)))
                    target_part = part
                else:
                    target_part = cursor_part
            binding = [identity["library_id"], [*page_binding, expanded_concepts, view_digest], generation]
            next_cursor = (None if explicit_part or target_part >= len(parts)
                           else _encode_cursor(db, "view_index", binding, target_part + 1))
            return {**library, "body": parts[target_part - 1], "part": target_part, "total_parts": len(parts),
                    "cursor": next_cursor}

    def read_diary(self, from_line: int = 1) -> dict:
        validate_tool_args("read_diary", {"from_line": from_line})
        with transaction(self.db_path) as db:
            text = _current_page(db)["text"]
        lines = text.removesuffix("\n").split("\n") if text else []
        total = len(lines)
        if from_line > max(1, total):
            raise error(codes.INVALID_ARGUMENT, field="arguments.from_line",
                        reason=INVALID_ARGUMENT_REASONS["from_line_out_of_range"].format(total=total))
        shown = []
        used = 0
        for index in range(from_line - 1, total):
            line = lines[index]
            used += len(line.encode("utf-8"))
            if shown and used > 8192:
                break
            shown.append(line)
        last = from_line - 1 + len(shown)
        return {
            "first": from_line if total else 0, "last": last, "total": total, "lines": shown,
            **({"next_line": last + 1} if last < total else {}),
        }

    def list_reviews(self) -> dict:
        """List every pending review without changing library usage or content state."""
        validate_tool_args("list_reviews", {})
        with transaction(self.db_path) as db:
            return {"pending_reviews": _reviews(db, include_context=True)}

    def query_concept(self, concept_ip: str) -> dict:
        validate_tool_args("query_concept", {"concept_ip": concept_ip})
        with transaction(self.db_path, write=True) as db:
            concept = _concept(db, concept_ip)
            concept_id = concept["object_id"]
            reviews = _reviews(db, concept_id=concept_id)
            pending_entries = {review["entry_ip"] for review in reviews}
            entries = [_entry_summary(row, pending_entries) for row in _concept_entries(db, concept_id)]
            _touch_concepts(db, [concept_id])
            return {
                "concept_ip": concept_ip, "name": concept["name"], "understanding": concept["understanding"],
                "entry_count": len(entries), "related_concepts": _related(db, concept_id),
                "entries": entries, "pending_reviews": reviews,
            }

    def query_entry(self, entry_ip: str) -> dict:
        validate_tool_args("query_entry", {"entry_ip": entry_ip})
        with transaction(self.db_path, write=True) as db:
            row = _entry(db, entry_ip)
            result = _entry_detail(db, row)
            _touch_concepts(db, [row["family_object_id"]])
            if self.seen_entry_ids is not None:
                self.seen_entry_ids.add(row["object_id"])
            return result

    def search_entries(
        self, query: str, mode: str = "literal", concept_ip: str | None = None,
        entry_ip: str | None = None, cursor: str | None = None, limit: int = 5,
    ) -> dict:
        args = {
            "query": query, "mode": mode, "limit": limit,
            **{key: value for key, value in (("concept_ip", concept_ip), ("entry_ip", entry_ip), ("cursor", cursor))
               if value is not None},
        }
        validate_tool_args("search_entries", args)
        normalized = query.translate(_ASCII_CASE)
        terms = [normalized] if mode == "literal" else sorted(set(normalized.split()))
        query_binding = [mode, terms, concept_ip, entry_ip, limit]
        constraints, params = [], []
        if concept_ip is not None:
            constraints.append("concept_ip = ?")
            params.append(concept_ip)
        if entry_ip is not None:
            constraints.append("entry_ip = ?")
            params.append(entry_ip)
        where = " WHERE " + " AND ".join(constraints) if constraints else ""
        with transaction(self.db_path, write=True) as db:
            generation = int(db.execute("SELECT value FROM meta WHERE key = 'content_generation'").fetchone()[0])
            binding = [self.library_id, query_binding, generation]
            offset = _decode_cursor(db, cursor, binding) if cursor is not None else 0
            rows = db.execute(
                _ENTRY_ADDRESSES + "SELECT * FROM addressed" + where + " ORDER BY concept_ip, entry_number",
                params,
            )
            results, concept_ids = [], []
            next_cursor = None
            skipped = 0
            for row in rows:
                match = _search_match(row, terms)
                if match is None:
                    continue
                if skipped < offset:
                    skipped += 1
                    continue
                if len(results) == limit:
                    next_cursor = _encode_cursor(db, "search_entries", binding, offset + limit)
                    break
                results.append(match)
                concept_ids.append(row["family_object_id"])
            return {"results": results, "concepts": _concept_views(db, concept_ids), "cursor": next_cursor}

    def mutate(self, tool: str, args: dict, *, actor: str = "ai") -> dict:
        validate_tool_args(tool, args)
        validate_non_blank_text(actor, "actor")
        with transaction(self.db_path, write=True) as db:
            receipt = request_receipt(db, tool, args)
            affected_pairs = set()
            if receipt is None:
                receipt = self._apply_write(db, tool, args, actor)
                record_request(db, tool, args, receipt)
                affected_pairs = {
                    (item["entry_ip"], item["target_ip"])
                    for item in receipt.get("affected_references", []) if item["review_level"] is not None
                }
            if tool in CONCEPT_ACTIONS:
                subject_field = "entry_ip" if tool == "move_entry" else "concept_ip"
                receipt.setdefault(subject_field, args[subject_field])
            elif tool == "set_focus":
                # Keep the focus out of the audit history. Identical retries supply the original list.
                receipt["concept_ips"] = args["concept_ips"]
            if tool not in BOARD_WRITES and (reminder := _reviews(
                db, include_context=bool(affected_pairs), context_pairs=affected_pairs,
            )):
                receipt["pending_reviews_reminder"] = reminder
            return receipt

    def _apply_write(self, db: sqlite3.Connection, tool: str, args: dict, actor: str) -> dict:
        action = WRITE_ACTIONS[tool]
        if tool in BOARD_WRITES:
            receipt, audit = self._write_board(db, tool, args, actor), True
        elif tool in ENTRY_ACTIONS:
            receipt, audit = self._write_entry(db, {**args, "action": action})
        else:
            receipt, audit = self._manage_concept(db, {**args, "action": action})
        if audit:
            if tool in ("create_entry", "update_entry", "delete_entry", "consolidate_entries"):
                db.execute(
                    """INSERT OR IGNORE INTO diary_page_changes(page, entry_ip)
                       SELECT page, ? FROM diary_pages WHERE closed_at IS NULL""", (args["entry_ip"],),
                )
            append_audit(db, actor, tool, action, receipt)
        return receipt

    def _write_board(self, db: sqlite3.Connection, tool: str, args: dict, actor: str) -> dict:
        if tool == "set_goal":
            db.execute("INSERT OR REPLACE INTO goal(id, text, set_at) VALUES (1, ?, ?)", (args["text"], now()))
            return {}
        if tool == "set_focus":
            ips = args["concept_ips"]
            if ips != _focus(db):
                for ip in ips:
                    _concept(db, ip)
                db.execute("DELETE FROM focus")
                db.executemany("INSERT INTO focus(position, concept_ip) VALUES (?, ?)", enumerate(ips))
                db.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'focus_revision'")
            return {}

        db.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'diary_revision'")
        page, text, was_over_trigger = _current_page(db)
        current_size = len(text.encode("utf-8"))
        if tool == "close_diary":
            if not text.strip():
                raise error(codes.DIARY_EMPTY)
            if current_size > self.fallback_bytes:
                raise error(codes.DIARY_NOT_ABSORBED, page_size=format_kb(current_size),
                            fall_back=format_kb(self.fallback_bytes))
            stamp = now()
            db.execute("UPDATE diary_pages SET closed_at = ? WHERE page = ?", (stamp, page))
            db.execute("INSERT INTO diary_pages(page, text, opened_at) VALUES (?, ?, ?)",
                       (page + 1, text.lstrip("\n"), stamp))
            return {}
        if tool == "write_diary":
            separator = "\n" if text and not text.endswith("\n") else ""
            text += separator + args["text"]
        else:
            old = args["old_text"]
            start = text.find(old)
            if start < 0:
                raise error(codes.DIARY_TEXT_NOT_FOUND)
            if text.find(old, start + 1) >= 0:
                raise error(codes.DIARY_TEXT_AMBIGUOUS)
            end = start + len(old)
            if args["new_text"] == "" and not old.endswith("\n"):
                if (start == 0 or text[start - 1] == "\n") and end < len(text) and text[end] == "\n":
                    end += 1
                elif start > 0 and text[start - 1] == "\n" and end == len(text):
                    start -= 1
            text = text[:start] + args["new_text"] + text[end:]
        size = len(text.encode("utf-8"))
        if size > self.limit_bytes and size > current_size:
            raise error(codes.DIARY_FULL, page_size=format_kb(current_size),
                        limit=format_kb(self.limit_bytes), fall_back=format_kb(self.fallback_bytes))

        was_over_trigger = was_over_trigger or max(current_size, size) > self.trigger_bytes
        db.execute("UPDATE diary_pages SET text = ?, was_over_trigger = ? WHERE page = ?",
                   (text, was_over_trigger, page))
        db.execute(
            """INSERT INTO diary_log(page, seq, tool, text, old_text, new_text, at, session_id)
               SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ?, ?, ?, ? FROM diary_log WHERE page = ?""",
            (page, tool, args.get("text"), args.get("old_text"), args.get("new_text"), now(), actor, page),
        )
        receipt = self._diary_sizes(size)
        if tool == "edit_diary" and was_over_trigger and size <= self.fallback_bytes:
            receipt["ready_to_close"] = True
        return receipt

    def write_entry(self, action: str | None = None, entry_ip: str | None = None, *, actor: str = "ai", **fields) -> dict:
        tool = next((name for name, value in ENTRY_ACTIONS.items() if value == action), None)
        return self.mutate(tool, {"entry_ip": entry_ip, **fields}, actor=actor)

    def _write_entry(self, db: sqlite3.Connection, args: dict) -> tuple[dict, bool]:
        seen_entry_ids = self.seen_entry_ids
        action = args["action"]
        entry_ip = args["entry_ip"]
        revision = metadata(db)["revision"]
        result = {"entry_ip": entry_ip, "status": action, "revision": revision}
        if action == "create":
            concept_ip, number = validate_entry_ip(entry_ip)
            concept_id = _concept(db, concept_ip)["object_id"]
            entries = _concept_entries(db, concept_id)
            if len(entries) >= CONCEPT_CAPACITY:
                raise error(codes.CONCEPT_FULL, concept_ip=concept_ip)
            unavailable = {row["entry_ip"] for row in entries}
            if entry_ip in unavailable:
                unavailable.update(_black_ips(db, concept_ip))
                next_number = next(
                    candidate for candidate in range(1, len(unavailable) + 2)
                    if f"{concept_ip}-{candidate}" not in unavailable
                )
                raise error(codes.ADDRESS_OCCUPIED, entry_ip=entry_ip, next_free_entry_ip=f"{concept_ip}-{next_number}")
            if _is_locked(db, entry_ip):
                raise error(codes.BLACK_IP_LOCKED, entry_ip=entry_ip)

            references = _submitted_references(db, args)
            stamp, entry_id = now(), uuid4().hex
            db.execute(
                "INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (entry_id, concept_id, number, *(args[field] for field in _CONTENT_FIELDS), stamp, stamp),
            )
            _replace_submitted_references(db, entry_id, references)
            if seen_entry_ids is not None:
                seen_entry_ids.add(entry_id)
            ref_summary = _write_reference_summary(db, entry_id)
            unlinked, missing = _bare_mentions(db, entry_ip, args, {ref["target_ip"] for ref in ref_summary})
            if unlinked:
                result["unlinked_mentions"] = unlinked
            if missing:
                result["missing_mentions"] = missing
            result.update(
                revision=_advance_content(db, [concept_id]),
                field_lengths={field: len(args[field]) for field in _PROSE_FIELDS},
                references=ref_summary, affected_references=[],
                concepts=_concept_views(db, [concept_id], with_entry_count=True),
            )
            return result, True

        if action == "consolidate":
            concept_ip, number = validate_entry_ip(entry_ip)
            source_ips_list = list(args["source_entry_ips"])
            source_rows = [_entry(db, ip) for ip in source_ips_list]
            source_concept_ip = source_rows[0]["concept_ip"]
            if any(row["concept_ip"] != source_concept_ip for row in source_rows):
                raise error(codes.INVALID_ARGUMENT, field="arguments.source_entry_ips",
                            reason=INVALID_ARGUMENT_REASONS["consolidate_same_concept"])
            if concept_ip != source_concept_ip:
                raise error(codes.INVALID_ARGUMENT, field="arguments.entry_ip",
                            reason=INVALID_ARGUMENT_REASONS["consolidate_target_concept"].format(
                                concept_ip=source_concept_ip))
            concept_id = source_rows[0]["family_object_id"]
            source_ips = set(source_ips_list)
            source_ids = {row["object_id"] for row in source_rows}
            if entry_ip not in source_ips:
                entries = _concept_entries(db, concept_id)
                unavailable = {row["entry_ip"] for row in entries if row["object_id"] not in source_ids}
                if entry_ip in unavailable:
                    unavailable.update(_black_ips(db, concept_ip))
                    next_number = next(
                        candidate for candidate in range(1, len(unavailable) + len(source_ids) + 2)
                        if f"{concept_ip}-{candidate}" not in unavailable
                    )
                    raise error(codes.ADDRESS_OCCUPIED, entry_ip=entry_ip,
                                next_free_entry_ip=f"{concept_ip}-{next_number}")
                if _is_locked(db, entry_ip):
                    raise error(codes.BLACK_IP_LOCKED, entry_ip=entry_ip)
            if seen_entry_ids is not None:
                unread = [row["entry_ip"] for row in source_rows if row["object_id"] not in seen_entry_ids]
                if unread:
                    raise error(codes.READ_BEFORE_CONSOLIDATE, entry_ips=", ".join(unread))

            references = _submitted_references(db, args, forbidden_ips=source_ips | {entry_ip})
            mapping = {
                row["object_id"]: (row["entry_ip"], entry_ip)
                for row in source_rows if row["entry_ip"] != entry_ip
            }
            rewrites, notices = _plan_rewrites(db, mapping, source_ids)

            marks = ",".join("?" for _ in source_ids)
            downstream_rows = db.execute(
                _REFERENCE_SELECT + f"""
                WHERE r.upstream_object_id IN ({marks}) AND r.status = 'live'
                ORDER BY downstream.entry_ip, r.field""",
                tuple(source_ids),
            ).fetchall()
            migrated_by_field: dict[tuple[str, str], list] = {}
            downstream_ids: set[str] = set()
            for row in downstream_rows:
                ds_id = row["downstream_object_id"]
                if ds_id in source_ids:
                    continue
                downstream_ids.add(ds_id)
                key = (ds_id, row["field"])
                if key not in migrated_by_field:
                    migrated_by_field[key] = [row["entry_ip"], 0]
                migrated_by_field[key][1] += row["occurrences"]

            stamp, new_entry_id = now(), uuid4().hex
            db.execute(f"DELETE FROM entry_references WHERE upstream_object_id IN ({marks}) AND status = 'live'",
                       tuple(source_ids))
            db.execute(f"DELETE FROM pending_reviews WHERE upstream_object_id IN ({marks}) AND level = 'grey'",
                       tuple(source_ids))
            db.executemany("DELETE FROM entries WHERE object_id = ?", [(eid,) for eid in source_ids])
            db.execute(
                "INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (new_entry_id, concept_id, number, *(args[field] for field in _CONTENT_FIELDS), stamp, stamp),
            )
            _replace_submitted_references(db, new_entry_id, references)
            for object_id, field, rewritten in rewrites:
                db.execute(f"UPDATE entries SET {field} = ?, updated_at = ? WHERE object_id = ?",
                           (rewritten, stamp, object_id))
            db.executemany(
                """INSERT INTO entry_references
                   (downstream_object_id, field, upstream_object_id, status, occurrences)
                   VALUES (?, ?, ?, 'live', ?)""",
                [(ds_id, field, new_entry_id, occ) for (ds_id, field), (_, occ) in migrated_by_field.items()],
            )
            db.executemany(
                """INSERT INTO pending_reviews VALUES (?, ?, 'updated', 'grey', NULL, ?)
                   ON CONFLICT(downstream_object_id, upstream_object_id) DO UPDATE SET
                       event = excluded.event, level = excluded.level,
                       pinned_target_ip = excluded.pinned_target_ip, updated_at = excluded.updated_at""",
                [(ds_id, new_entry_id, stamp) for ds_id in sorted(downstream_ids)],
            )
            affected = [
                {
                    "entry_ip": ds_ip, "target_ip": entry_ip, "field": field,
                    "occurrences": occ, "review_level": "grey_updated",
                }
                for (_, field), (ds_ip, occ) in sorted(migrated_by_field.items(), key=lambda kv: (kv[1][0], kv[0][1]))
            ]
            if seen_entry_ids is not None:
                seen_entry_ids.difference_update(source_ids)
                seen_entry_ids.add(new_entry_id)
            ref_summary = _write_reference_summary(db, new_entry_id)
            if notices:
                result["auto_rewritten_references"] = notices
                result["auto_rewrite_notice"] = AUTO_REWRITE_NOTICE
            unlinked, missing = _bare_mentions(
                db, entry_ip, args, {ref["target_ip"] for ref in ref_summary}, exclude_ips=source_ips,
            )
            if unlinked:
                result["unlinked_mentions"] = unlinked
            if missing:
                result["missing_mentions"] = missing
            result.update(
                revision=_advance_content(db, [concept_id]),
                consolidated_entry_ips=source_ips_list,
                field_lengths={field: len(args[field]) for field in _PROSE_FIELDS},
                references=ref_summary, affected_references=affected,
                concepts=_concept_views(db, [concept_id], with_entry_count=True),
            )
            return result, True

        entry = _entry(db, entry_ip)
        entry_id = entry["object_id"]
        concept_id = entry["family_object_id"]
        if action == "delete":
            result["affected_references"] = _delete_entries(db, {entry_id})
            if seen_entry_ids is not None:
                seen_entry_ids.discard(entry_id)
            result["revision"] = _advance_content(db, [concept_id])
            result["concepts"] = _concept_views(db, [concept_id], with_entry_count=True)
            return result, True
        if action == "ack_review":
            upstream_id = _ack_review_target(db, entry, args.get("target_ip"))
            if seen_entry_ids is not None and entry_id not in seen_entry_ids:
                raise error(codes.READ_BEFORE_ACK, entry_ip=entry_ip)
            db.execute(
                """DELETE FROM pending_reviews WHERE downstream_object_id = ? AND level = 'grey'
                   AND (? IS NULL OR upstream_object_id = ?)""",
                (entry_id, upstream_id, upstream_id),
            )
            result["reason"] = args["reason"].strip()
            return result, True

        if seen_entry_ids is not None and ("explanation" in args or "evidence_chain" in args) and entry_id not in seen_entry_ids:
            raise error(codes.READ_BEFORE_UPDATE, entry_ip=entry_ip)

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
            if "belief" in changes or "confidence" in changes:
                affected = _propagate(db, {entry_id}, deleted=False)
            result["revision"] = _advance_content(db, [concept_id])
            if "belief" in changes:
                retained = [field for field in ("explanation", "evidence_chain") if field not in args]
                if retained:
                    result["retained_fields"] = retained
                    result["retained_fields_notice"] = _retained_notice(retained, changes)
        ref_summary = _write_reference_summary(db, entry_id)
        unlinked, missing = _bare_mentions(db, entry_ip, args, {ref["target_ip"] for ref in ref_summary})
        if unlinked:
            result["unlinked_mentions"] = unlinked
        if missing:
            result["missing_mentions"] = missing
        result.update(
            field_lengths={field: len(args.get(field, entry[field])) for field in _PROSE_FIELDS},
            references=ref_summary, affected_references=affected,
            concepts=_concept_views(db, [concept_id], with_entry_count=True),
        )
        return result, bool(changes)

    def manage_concept(self, action: str | None = None, *, actor: str = "ai", **fields) -> dict:
        tool = next((name for name, value in CONCEPT_ACTIONS.items() if value == action), None)
        return self.mutate(tool, fields, actor=actor)

    def _manage_concept(self, db: sqlite3.Connection, args: dict) -> tuple[dict, bool]:
        action = args["action"]
        revision = metadata(db)["revision"]
        result = {"action": action, "revision": revision}
        if action == "move_entry":
            result["entry_ip"] = args["entry_ip"]
        else:
            result["concept_ip"] = args["concept_ip"]
        if action == "create":
            ip = args["concept_ip"]
            _check_new_concept(db, ip)
            if locked := _black_ips(db, ip):
                raise error(codes.BLACK_IP_LOCKED, concept_ip=ip, locked_ips=sorted(locked))
            concept_id = _insert_concept(db, ip, args["name"], args["understanding"])
            touched, focal = {concept_id}, [concept_id]
            _note_duplicate_name(db, result, args["name"], concept_id)
        elif action == "update":
            concept = _concept(db, args["concept_ip"])
            concept_id = concept["object_id"]
            columns = {"name": "name", "understanding": "topic_description"}
            changes = {field: args[field] for field in columns if field in args and args[field] != concept[field]}
            focal = [concept_id]
            if not changes:
                result["concepts"] = _concept_views(db, focal, with_entry_count=True)
                return result, False
            assignments = ", ".join(f"{columns[field]} = ?" for field in changes)
            db.execute(
                f"UPDATE families SET {assignments}, updated_at = ? WHERE object_id = ?",
                (*changes.values(), now(), concept_id),
            )
            touched = {concept_id}
            if "name" in changes:
                _note_duplicate_name(db, result, changes["name"], concept_id)
        elif action == "delete":
            concept = _concept(db, args["concept_ip"])
            concept_id = concept["object_id"]
            entries = _concept_entries(db, concept_id)
            if entries and not args.get("cascade", False):
                raise error(codes.CONCEPT_NOT_EMPTY, concept_ip=args["concept_ip"])
            result["affected_references"] = _delete_entries(db, {row["object_id"] for row in entries})
            result["lost_related_concepts"] = _related(db, concept_id)
            db.execute("DELETE FROM families WHERE object_id = ?", (concept_id,))
            touched, focal = set(), []
        elif action in ("relate", "unrelate"):
            ips = {"concept_ip": args["concept_ip"], "other_concept_ip": args["other_concept_ip"]}
            if ips["concept_ip"] == ips["other_concept_ip"]:
                raise error(codes.SAME_CONCEPT, **ips)
            focal = [_concept(db, ip)["object_id"] for ip in ips.values()]
            if action == "relate":
                if not _link(db, *focal, revision + 1):
                    raise error(codes.CONCEPTS_ALREADY_RELATED, **ips)
            elif not db.execute("DELETE FROM concept_relations WHERE a_object_id = ? AND b_object_id = ?",
                                sorted(focal)).rowcount:
                raise error(codes.CONCEPTS_NOT_RELATED, **ips)
            result.update(ips)
            touched = focal
        else:
            details, touched, focal, changed = _relocate(db, args, revision + 1)
            result.update(details)
            if not changed:
                result["concepts"] = _concept_views(db, focal, with_entry_count=True)
                return result, False
            if action == "differentiate":
                _note_duplicate_name(db, result, args["name"], focal[1])
                result.setdefault("hints", []).insert(0, RECEIPT_HINTS["differentiate"].format(
                    new_concept_ip=args["new_concept_ip"], concept_ip=args["concept_ip"],
                ))
            elif action == "merge":
                result.setdefault("hints", []).insert(0, RECEIPT_HINTS["merge"].format(
                    concept_ip=args["concept_ip"], target_concept_ip=args["target_concept_ip"],
                ))
        result["revision"] = _advance_content(db, touched)
        if focal:
            result["concepts"] = _concept_views(db, focal, with_entry_count=True)
        return result, True

    def get_current_pending_reviews_reminder(self) -> list[dict]:
        with transaction(self.db_path) as db:
            return _reviews(db)

    def admin_inspect(self) -> dict:
        with transaction(self.db_path) as db:
            boards = self._boards(db)
            return {**metadata(db), **boards, **_index(db, boards["focus"])}

    def admin_entry(self, entry_ip: str) -> dict:
        validate_tool_args("query_entry", {"entry_ip": entry_ip})
        with transaction(self.db_path) as db:
            return _entry_detail(db, _entry(db, entry_ip))

    def admin_search(
        self, query: str, mode: str = "literal", concept_ip: str | None = None,
        entry_ip: str | None = None, cursor: str | None = None, limit: int = 5,
    ) -> dict:
        return self.search_entries(query, mode=mode, concept_ip=concept_ip, entry_ip=entry_ip, cursor=cursor, limit=limit)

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
