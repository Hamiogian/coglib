"""Render MCP text views (the AUI) from the structured tool payloads."""

import json
import re

from .contract import BOARD_TEXTS, CONCEPT_CAPACITY, RENDER_TEXTS, REQUIREMENTS, format_kb
from .engine import BOARD_WRITES, CONCEPT_ACTIONS, DEFAULT_PART_BYTES, ENTRY_ACTIONS


def _attr(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", value.replace('"', "'"))


def _related_line(related: list[dict] | None) -> str | None:
    if not related:
        return None
    return "related: " + ", ".join(f"{concept['concept_ip']} ({concept['name']})" for concept in related)


def _group_by_target(items: list[dict], level_key: str) -> list[tuple[str, str, list[str]]]:
    """Group downstream entries by (level, referenced entry): black before grey, then by target address."""
    groups: dict[tuple[str, str], list[str]] = {}
    for item in items:
        entries = groups.setdefault((item[level_key], item["target_ip"]), [])
        if item["entry_ip"] not in entries:
            entries.append(item["entry_ip"])
    order = sorted(groups, key=lambda key: (key[0] != "black", key[1]))
    return [(level, target, sorted(groups[level, target])) for level, target in order]


def _render_review_alert(reviews: list[dict]) -> str:
    if not reviews:
        return ""
    black = sum(1 for review in reviews if review.get("level") == "black")
    grey = len(reviews) - black
    lines = [f'<coglib:review_alert black="{black}" grey="{grey}">']
    # One line per referenced entry and level: the instruction is said once for everything it applies to.
    for level, target, entries in _group_by_target(reviews, "level"):
        names, many = ", ".join(entries), len(entries) > 1
        verb = "reference" if many else "references"
        if level == "black":
            lines.append(
                f"- [black] {names} {verb} @{target}, which was deleted: "
                f"remove the dead reference or delete the {'entries' if many else 'entry'}"
            )
        else:
            lines.append(
                f"- [grey] {names} {verb} @{target}, which was revised: "
                f"check {'them' if many else 'it'}, then update or ack_review"
            )
    lines.append("</coglib:review_alert>")
    return "\n".join(lines)


def _with_review_alert(text: str, reviews: list[dict] | None) -> str:
    alert = _render_review_alert(reviews or [])
    return f"{text}\n\n{alert}" if alert else text


def _write_review_alert(result: dict) -> str:
    reviews = result.get("pending_reviews_reminder") or []
    if not reviews:
        return ""
    affected_pairs = {
        (item["entry_ip"], item["target_ip"])
        for item in result.get("affected_references", [])
    }
    if "concepts" in result:
        focal_concepts = {concept["concept_ip"] for concept in result.get("concepts") or []}
    elif result.get("entry_ip"):
        focal_concepts = {result["entry_ip"].rsplit("-", 1)[0]}
    else:
        focal_concepts = set()
    shown = [
        review for review in reviews
        if (review["entry_ip"], review["target_ip"]) in affected_pairs
        or review["entry_ip"].rsplit("-", 1)[0] in focal_concepts
    ]
    black = sum(1 for review in reviews if review.get("level") == "black")
    grey = len(reviews) - black
    lines = [f'<coglib:review_alert black="{black}" grey="{grey}">']
    alert = _render_review_alert(shown)
    if alert:
        lines.extend(alert.splitlines()[1:-1])
    hidden = len(reviews) - len(shown)
    if hidden:
        lines.append(f"- {hidden} pending elsewhere; list_reviews shows them all")
    lines.append("</coglib:review_alert>")
    return "\n".join(lines)


def _with_write_review_alert(text: str, result: dict) -> str:
    alert = _write_review_alert(result)
    return f"{text}\n\n{alert}" if alert else text


def _render_error(result: dict) -> str:
    lines = [f"[error {result['code']}] {result['message']}"]
    details = result.get("details") or {}
    if "conflicts" in details:
        lines.append("conflicts:")
        for conflict in details["conflicts"]:
            sources = ", ".join(conflict["source_entry_ips"]) or "concept-wide black lock"
            lines.append(f"- {conflict['destination_ip']}: {conflict['kind']} (from: {sources})")
    if "violations" in details:
        lines.append("over-length fields:")
        for violation in details["violations"]:
            lines.append(
                f"- {violation['entry_ip']}.{violation['field']}: {violation['resulting_length']} characters after rewriting"
            )
    for key, value in details.items():
        if key not in ("conflicts", "violations"):
            display = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
            lines.append(f"- {key}: {display}")
    return "\n".join(lines)


def _entries_label(count: int, *, heading: bool = False) -> str:
    if heading and count >= CONCEPT_CAPACITY:
        return RENDER_TEXTS["belief_count_most"].format(count=count)
    if count == 1:
        return RENDER_TEXTS["belief_count_one"]
    return RENDER_TEXTS["belief_count"].format(count=count)


def _folded_concept(concept: dict) -> str:
    return (
        f"- {concept['concept_ip']} — {concept['name']} ({_entries_label(concept['entry_count'], heading=True)}): "
        f"{concept['understanding']}"
    )


def _expanded_concept_units(concept: dict) -> list[str]:
    lines = [
        f"## {concept['concept_ip']} — {concept['name']} ({_entries_label(concept['entry_count'], heading=True)})",
        f"understanding: {concept['understanding']}",
    ]
    if related := _related_line(concept.get("related_concepts")):
        lines.append(related)
    first_end = len(lines) + 1  # Heading, context and the first entry (or the empty marker).
    entries = concept["entries"]
    if not entries:
        lines.append(RENDER_TEXTS["no_beliefs"])
    for entry in entries:
        pending = " [pending review]" if entry.get("has_pending_reviews") else ""
        lines.append(f"- {entry['entry_ip']} [{entry['confidence']}]{pending}: {entry['belief']}")
    return ["\n".join(lines[:first_end]), *lines[first_end:]]


def _library_label(result: dict) -> tuple[str, str]:
    library_id = result["library_id"]
    name = result.get("library_name")
    return library_id, name if name is not None else "unnamed"


_DIARY_NEAR_LIMIT_BYTES = 1024  # the buffer is all but used up: the firm tone starts here


def _diary_notice(diary: dict, *, in_index: bool = False) -> str | None:
    size, limit = diary["size_bytes"], diary["limit_bytes"]
    if diary.get("ready_to_close"):
        key = "ready_to_close"
    elif size > limit - _DIARY_NEAR_LIMIT_BYTES and size > diary["trigger_bytes"]:
        key = "absorb_now"
    elif size > diary["trigger_bytes"]:
        key = "absorb_invitation"
    else:
        return None
    return BOARD_TEXTS[key].format(size=format_kb(size), limit=format_kb(limit),
                                   fallback=format_kb(diary["fallback_bytes"]))


def index_parts(result: dict, part_bytes: int | None = DEFAULT_PART_BYTES) -> list[str]:
    """Pack the rendered body, counting separators and continuation headings within the budget."""
    parts = []
    chunks = []
    used = 0

    def append(unit: str, separator: str = "\n\n", continued: str = "") -> None:
        nonlocal used
        size = len(unit.encode("utf-8"))
        if chunks and part_bytes is not None and used + len(separator) + size > part_bytes:
            parts.append("".join(chunks))
            chunks.clear()
            used = 0
        prefix = separator if chunks else continued
        chunks.extend((prefix, unit))
        used += len(prefix.encode("utf-8")) + size

    _, name = _library_label(result)
    concepts = result["concepts"]
    heading = "# Cognitive library " + re.sub(r"[\r\n]+", " ", name)
    expanded = [concept for concept in concepts if "entries" in concept]
    folded = [concept for concept in concepts if "entries" not in concept]
    if concepts:
        heading += " — " + RENDER_TEXTS["index_heading_counts"].format(
            total=len(concepts), expanded=len(expanded), folded=len(folded),
        )
    append(_with_review_alert(heading, result.get("pending_reviews")))
    goal_key = "index_goal" if result["goal"] else "index_goal_empty"
    append(BOARD_TEXTS[goal_key].format(goal=result["goal"]))
    diary = result["diary"]
    if text := diary["text"]:
        lines = text.removesuffix("\n").split("\n")
        if text.endswith("\n"):
            lines[-1] += "\n"
        append(BOARD_TEXTS["index_diary_heading"].format() + "\n" + lines[0])
        for line in lines[1:]:
            append(line, "\n", BOARD_TEXTS["index_diary_continued"].format() + "\n")
        if notice := _diary_notice(diary, in_index=True):
            append(notice, "\n")
    else:
        append(BOARD_TEXTS["index_diary_empty"].format())
    if not concepts:
        append("This library has no concepts yet. Create one with create_concept to start.")
    for concept in expanded:
        units = _expanded_concept_units(concept)
        whole = "\n".join(units)
        if part_bytes is None or len(whole.encode("utf-8")) <= part_bytes:
            append(whole)
        else:
            append(units[0])
            continued = BOARD_TEXTS["index_concept_continued"].format(**concept) + "\n"
            for entry in units[1:]:
                append(entry, "\n", continued)
    if folded:
        append("## Folded concepts (read with query_concept or search_entries)\n" + _folded_concept(folded[0]))
        for concept in folded[1:]:
            append(_folded_concept(concept), "\n")
    parts.append("".join(chunks))
    return parts


def _render_view_index(result: dict) -> str:
    library_id, name = _library_label(result)
    part_attr = ""
    if "part" in result:
        part_attr = f' part="{result["part"]}/{result["total_parts"]}"'
        body = result["body"]
    else:
        body, = index_parts(result, part_bytes=None)
    text = (
        f'<coglib:beliefs view="index" library="{_attr(name)}" id="{_attr(library_id)}"{part_attr}>\n'
        f"{body}\n</coglib:beliefs>"
    )
    if result.get("cursor"):
        text += "\n" + BOARD_TEXTS["index_part_more"].format(next_part=result["part"] + 1, **result)
    return text


def _render_read_diary(result: dict) -> str:
    lines = [BOARD_TEXTS["read_diary_open"].format(**result)]
    lines.extend(f"{n}\t{line}" for n, line in enumerate(result["lines"], result["first"]))
    lines.append(BOARD_TEXTS["read_diary_close"].format())
    if "next_line" in result:
        lines.append(BOARD_TEXTS["read_diary_more"].format(**result))
    return "\n".join(lines)


def _render_board_receipt(tool: str, result: dict) -> str:
    receipt = BOARD_TEXTS[tool + "_receipt"].format()
    if tool in ("write_diary", "edit_diary") and (notice := _diary_notice(result)):
        return receipt + "\n" + notice
    return receipt


def _render_query_concept(result: dict) -> str:
    body = "\n".join(_expanded_concept_units(result))
    text = (
        f'<coglib:beliefs view="concept" concept="{_attr(result["concept_ip"])}">\n'
        f"{body}\n</coglib:beliefs>"
    )
    return _with_review_alert(text, result.get("pending_reviews"))


def _occurrences(reference: dict) -> str:
    count = reference["occurrences"]
    return f" ×{count}" if count > 1 else ""


def _concept_lines(concepts: list[dict] | None) -> list[str]:
    lines = []
    for concept in concepts or []:
        line = f"concept {concept['concept_ip']} — {concept['name']}"
        if "entry_count" in concept:
            line += f" ({_entries_label(concept['entry_count'])})"
        lines.append(line)
        if related := _related_line(concept.get("related_concepts")):
            lines.append(f"  {related}")
    return lines


def _receipt_concept_lines(tool_name: str, result: dict) -> list[str]:
    concepts = result.get("concepts") or []
    lines = _concept_lines(concepts)
    if tool_name == "create_entry":
        receiving_ips = {result["entry_ip"].partition("-")[0]}
    elif tool_name == "write_entries":
        receiving_ips = {item["entry_ip"].partition("-")[0] for item in result["outcomes"]
                         if item["tool"] == "create_entry" and "error" not in item}
    elif tool_name in ("move_entry", "merge_concept") and result.get("address_mappings"):
        # All entries in a move or merge share a destination concept.
        mapping = result["address_mappings"][0]
        receiving_ip = mapping["to"].partition("-")[0]
        if receiving_ip == mapping["from"].partition("-")[0]:
            return lines
        receiving_ips = {receiving_ip}
    else:
        return lines
    for concept in concepts:
        count = concept.get("entry_count", 0)
        if concept["concept_ip"] in receiving_ips and count >= RENDER_TEXTS["still_one_thing_from"]:
            lines.append(RENDER_TEXTS["still_one_thing"].format(concept_ip=concept["concept_ip"], count=count))
    return lines


def _render_query_entry(result: dict) -> str:
    lines = [
        f'<coglib:beliefs view="entry" entry="{_attr(result["entry_ip"])}" '
        f'concept="{_attr(result["concept_ip"])}" confidence="{_attr(result["confidence"])}">',
        f"belief: {result['belief']}",
        "",
        "explanation:",
        result["explanation"],
        "",
        "evidence_chain:",
        result["evidence_chain"],
    ]
    outbound = result.get("outbound_references") or []
    inbound = result.get("inbound_references") or []
    if outbound or inbound:
        lines.extend(("", "references:"))
    if outbound:
        references = []
        for ref in outbound:
            broken = ", broken" if ref["status"] != "live" else ""
            references.append(f"@{ref['target_ip']} ({ref['field']}{broken}{_occurrences(ref)})")
        lines.append(f"- depends on: {', '.join(references)}")
    if inbound:
        references = ", ".join(f"{ref['entry_ip']} ({ref['field']}{_occurrences(ref)})" for ref in inbound)
        lines.append(f"- referenced by: {references}")
    if concept_lines := _concept_lines(result.get("concepts")):
        lines.extend(("", *concept_lines))
    lines.append("</coglib:beliefs>")
    return _with_review_alert("\n".join(lines), result.get("pending_reviews"))


def _render_search_entries(result: dict) -> str:
    results = result.get("results") or []
    cursor = result.get("cursor")
    has_more = ' has_more="true"' if cursor is not None else ""
    lines = [f'<coglib:beliefs view="search" results="{len(results)}"{has_more}>']
    if not results:
        lines.append(RENDER_TEXTS["search_empty"].format())
    for idx, item in enumerate(results, start=1):
        if idx > 1:
            lines.append("")
        fields = ", ".join(item["matched_fields"])
        lines.append(f"{idx}. {item['entry_ip']} [{item['confidence']}] (concept {item['concept_ip']}; matched: {fields})")
        lines.append(f"   belief: {item['belief']}")
        for fragment in item.get("fragments") or []:
            lines.append(f"   fragment [{fragment['field']}]: {fragment['text']}")
    if concepts := result.get("concepts"):
        lines.extend(("", "concepts in these results:"))
        for concept in concepts:
            related = _related_line(concept.get("related_concepts"))
            lines.append(f"- {concept['concept_ip']} — {concept['name']}" + (f"; {related}" if related else ""))
    if cursor is not None:
        lines.extend(("", f"next page cursor: {cursor}"))
    lines.append("</coglib:beliefs>")
    return "\n".join(lines)


def _render_guide(result: dict) -> str:
    example = result["epistemic_example"]
    arguments = json.dumps(example["arguments"], ensure_ascii=False, indent=2)
    sections = [
        f"# coglib guide (v{result['version']})",
        result["initialize_instructions"],
    ]
    if manual := result.get("guide_manual"):
        sections.append(manual)
    sections.append(f"## Layered write example ({example['context']})\ntool: {example['tool']}\n{arguments}")
    return "\n\n".join(sections)


def _render_list_libraries(result: dict) -> str:
    libraries = result.get("libraries") or []
    if not libraries:
        return "No libraries in this workspace yet; call bind_library to create and bind one."
    lines = [f"# Libraries ({len(libraries)})"]
    for row in libraries:
        if row["session_liveness"] == "online":
            state = "bound, online"
        elif row["binding_status"] == "bound":
            state = "bound, offline"
        else:
            state = "unbound"
        name = row["library_name"] or "unnamed"
        lines.append(f"- {row['library_id']} | {name} | {state} | created {row['created_at']}")
    return "\n".join(lines)


def _append_duplicate_warning(lines: list[str], result: dict) -> None:
    if "duplicate_name_library_ids" in result:
        library_ids = ", ".join(result["duplicate_name_library_ids"])
        lines.append(f"note: {result['duplicate_name_warning']} Libraries with this name: {library_ids}")


def _render_bind_library(result: dict) -> str:
    library_id, name = _library_label(result)
    identity = f"{library_id} ({name})"
    if result["status"] == "bound":
        lines = [f"Bound to library {identity}."]
    else:
        lines = [
            f"Waiting for takeover approval: {identity}",
            f"request_id: {result['request_id']}",
            result["message"],
        ]
    _append_duplicate_warning(lines, result)
    return _with_review_alert("\n".join(lines), result.get("pending_reviews_reminder"))


def _render_rename_library(result: dict) -> str:
    previous = result.get("previous_name") or "unnamed"
    lines = [f"Renamed library {result['library_id']}: {previous} -> {result['library_name']}"]
    _append_duplicate_warning(lines, result)
    return "\n".join(lines)


_REVIEW_LABELS = {"grey_updated": "grey review", "black_deleted": "black link", None: "co-deleted"}


def _append_affected_references(lines: list[str], result: dict) -> None:
    if affected := [item for item in result.get("affected_references", []) if item.get("review_level") is None]:
        lines.append("downstream entries affected:")
        for level, target, entries in _group_by_target(affected, "review_level"):
            lines.append(f"- {', '.join(entries)} <- @{target} ({_REVIEW_LABELS[level]})")


def _entry_receipt_heading(tool_name: str, result: dict) -> str:
    return f"{tool_name} {result['entry_ip']} done (revision r{result['revision']})"


def _render_entry_receipt(tool_name: str, result: dict) -> str:
    lines = [_entry_receipt_heading(tool_name, result)]
    if lengths := result.get("field_lengths"):
        limits = REQUIREMENTS["writing_and_concept_rules"]["rewrite_length_preflight"]["limits_in_unicode_code_points"]
        near_limit = [
            f"{field} {lengths[field]}/{limits[field]}"
            for field in ("belief", "explanation", "evidence_chain")
            if field in lengths and lengths[field] * 5 >= limits[field] * 4
        ]
        if near_limit:
            lines.append(f"near limit: {', '.join(near_limit)}")
    if references := result.get("references"):
        targets = ", ".join(f"@{ref['target_ip']} ({ref['field']})" for ref in references)
        lines.append(f"references: {targets}")
    _append_affected_references(lines, result)
    if retained := result.get("retained_fields"):
        lines.append(f"kept fields ({', '.join(retained)}): {result['retained_fields_notice']}")
    lines.extend(_receipt_concept_lines(tool_name, result))
    return _with_write_review_alert("\n".join(lines), result)


def _render_concept_receipt(tool_name: str, result: dict) -> str:
    subject = result.get("entry_ip") if tool_name == "move_entry" else result.get("concept_ip")
    if tool_name in ("relate_concepts", "unrelate_concepts"):
        lines = [RENDER_TEXTS[tool_name + "_receipt"].format(**result)]
    else:
        lines = [f"{tool_name} {subject} done (revision r{result['revision']})"]
    if mappings := result.get("address_mappings"):
        addresses = ", ".join(f"{mapping['from']} -> {mapping['to']}" for mapping in mappings)
        lines.append(f"addresses: {addresses}")
    if rewrites := result.get("auto_rewritten_references"):
        lines.append("references rewritten in other entries:")
        for ref in rewrites:
            lines.append(
                f"- {ref['entry_ip']} ({ref['field']}): @{ref['from_ip']} -> @{ref['to_ip']} (×{ref['occurrences']})"
            )
        lines.append(result["auto_rewrite_notice"])
    _append_affected_references(lines, result)
    if "lost_related_concepts" in result:
        lost = result["lost_related_concepts"]
        if lost:
            names = ", ".join(f"{concept['concept_ip']} ({concept['name']})" for concept in lost)
            lines.append(f"lost related concepts: {names}")
    if duplicates := result.get("duplicate_name_concept_ips"):
        lines.append(f"same name as: {', '.join(duplicates)}")
    lines.extend(_receipt_concept_lines(tool_name, result))
    for hint in result.get("hints") or []:
        lines.append(f"hint: {hint}")
    return _with_write_review_alert("\n".join(lines), result)


def _render_write_entries(result: dict) -> str:
    lines = [RENDER_TEXTS["write_entries_summary"].format(**result)]
    for number, item in enumerate(result["outcomes"], 1):
        if "error" in item:
            details = _render_error(item["error"]).split("\n")
            lines.append(f"#{number} " + details[0])
            lines.extend("  " + line for line in details[1:])
            skipped = ", ".join(f"#{n}" for n in range(number + 1, number + result["skipped"] + 1))
            lines.append(RENDER_TEXTS["write_entries_stopped"].format(number=number, skipped=skipped))
        else:
            lines.append(f"#{number} " + _entry_receipt_heading(item["tool"], item))
    lines.extend(_receipt_concept_lines("write_entries", result))
    return _with_write_review_alert("\n".join(lines), result)


_RENDERERS = {
    "write_entries": _render_write_entries,
    "list_reviews": lambda result: _render_review_alert(result.get("pending_reviews") or []) or "No pending reviews.",
    "view_index": _render_view_index,
    "read_diary": _render_read_diary,
    "query_concept": _render_query_concept,
    "query_entry": _render_query_entry,
    "search_entries": _render_search_entries,
    "coglib_guide": _render_guide,
    "list_libraries": _render_list_libraries,
    "bind_library": _render_bind_library,
    "rename_library": _render_rename_library,
}


def render_tool_result(tool_name: str, result: dict, *, is_error: bool = False) -> str:
    if is_error:
        return _render_error(result)
    if tool_name in BOARD_WRITES:
        return _render_board_receipt(tool_name, result)
    if tool_name in ENTRY_ACTIONS:
        return _render_entry_receipt(tool_name, result)
    if tool_name in CONCEPT_ACTIONS:
        return _render_concept_receipt(tool_name, result)
    renderer = _RENDERERS.get(tool_name)
    return renderer(result) if renderer else json.dumps(result, ensure_ascii=False)
