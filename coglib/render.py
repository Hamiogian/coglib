"""Render MCP text views (the AUI) from the structured tool payloads."""

import json
import re


def _attr(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", value.replace('"', "'"))


def _related_line(related: list[dict] | None) -> str | None:
    if not related:
        return None
    return "related: " + ", ".join(f"{concept['concept_ip']} ({concept['name']})" for concept in related)


def _render_review_alert(reviews: list[dict]) -> str:
    if not reviews:
        return ""
    ordered = sorted(reviews, key=lambda review: review.get("level") != "black")
    black = sum(1 for review in ordered if review.get("level") == "black")
    grey = len(ordered) - black
    lines = [f'<coglib:review_alert black="{black}" grey="{grey}">']
    for review in ordered:
        location = f"{review['entry_ip']} ({', '.join(review['fields'])}) references @{review['target_ip']}"
        if review.get("level") == "black":
            lines.append(f"- [black] {location}, which was deleted: remove the dead reference or delete the entry")
        else:
            lines.append(f"- [grey] {location}, which was revised: check it, then update or ack_review")
    lines.append("</coglib:review_alert>")
    return "\n".join(lines)


def _with_review_alert(text: str, reviews: list[dict] | None) -> str:
    alert = _render_review_alert(reviews or [])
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


def _entries_label(count: int) -> str:
    return f"{count} {'entry' if count == 1 else 'entries'}"


def _folded_concept(concept: dict) -> str:
    return (
        f"- {concept['concept_ip']} — {concept['name']} ({_entries_label(concept['entry_count'])}): "
        f"{concept['understanding']}"
    )


def _expanded_concept(concept: dict) -> str:
    lines = [
        f"## {concept['concept_ip']} — {concept['name']} ({_entries_label(concept['entry_count'])})",
        f"understanding: {concept['understanding']}",
    ]
    if related := _related_line(concept.get("related_concepts")):
        lines.append(related)
    entries = concept["entries"]
    if not entries:
        lines.append("(no entries)")
    for entry in entries:
        pending = " [pending review]" if entry.get("has_pending_reviews") else ""
        lines.append(f"- {entry['entry_ip']} [{entry['confidence']}]{pending}: {entry['belief']}")
    return "\n".join(lines)


def _library_label(result: dict) -> tuple[str, str]:
    library_id = result["library_id"]
    name = result.get("library_name")
    return library_id, name if name is not None else "unnamed"


def _render_view_index(result: dict) -> str:
    library_id, name = _library_label(result)
    concepts = result["concepts"]
    heading = "# Cognitive library " + re.sub(r"[\r\n]+", " ", f"{name} ({library_id})")
    if not concepts:
        body = f"{heading}\nThis library has no concepts yet. Create one with manage_concept to start."
    else:
        expanded = [concept for concept in concepts if "entries" in concept]
        folded = [concept for concept in concepts if "entries" not in concept]
        sections = [
            f"{heading} — {len(concepts)} concepts: {len(expanded)} expanded, {len(folded)} folded"
        ]
        sections.extend(_expanded_concept(concept) for concept in expanded)
        if folded:
            sections.append("\n".join([
                "## Folded concepts (read with query_concept or search_entries)",
                *(_folded_concept(concept) for concept in folded),
            ]))
        body = "\n\n".join(sections)
    text = (
        f'<coglib:beliefs view="index" library="{_attr(name)}" id="{_attr(library_id)}">\n'
        f"{body}\n</coglib:beliefs>"
    )
    return _with_review_alert(text, result.get("pending_reviews"))


def _render_query_concept(result: dict) -> str:
    text = (
        f'<coglib:beliefs view="concept" concept="{_attr(result["concept_ip"])}" count="{result["entry_count"]}">\n'
        f"{_expanded_concept(result)}\n</coglib:beliefs>"
    )
    return _with_review_alert(text, result.get("pending_reviews"))


def _occurrences(reference: dict) -> str:
    count = reference["occurrences"]
    return f" ×{count}" if count > 1 else ""


def _concept_lines(concepts: list[dict] | None) -> list[str]:
    lines = []
    for concept in concepts or []:
        lines.append(f"concept {concept['concept_ip']} — {concept['name']}")
        if related := _related_line(concept.get("related_concepts")):
            lines.append(f"  {related}")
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
        lines.append("No matching entries.")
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
    if affected := result.get("affected_references"):
        lines.append("downstream entries affected:")
        for ref in affected:
            level = _REVIEW_LABELS[ref["review_level"]]
            lines.append(f"- {ref['entry_ip']} ({ref['field']}) <- @{ref['target_ip']} ({level})")


def _render_write_entry(result: dict) -> str:
    lines = [f"write_entry({result['status']}) {result['entry_ip']} done (revision r{result['revision']})"]
    if lengths := result.get("field_lengths"):
        fields = " / ".join(f"{field} {length}" for field, length in lengths.items())
        lines.append(f"lengths: {fields}")
    if references := result.get("references"):
        targets = ", ".join(f"@{ref['target_ip']} ({ref['field']})" for ref in references)
        lines.append(f"references: {targets}")
    _append_affected_references(lines, result)
    if retained := result.get("retained_fields"):
        lines.append(f"kept fields ({', '.join(retained)}): {result['retained_fields_notice']}")
    lines.extend(_concept_lines(result.get("concepts")))
    return _with_review_alert("\n".join(lines), result.get("pending_reviews_reminder"))


def _render_manage_concept(result: dict) -> str:
    lines = [f"manage_concept({result['action']}) done (revision r{result['revision']})"]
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
    lines.extend(_concept_lines(result.get("concepts")))
    for hint in result.get("hints") or []:
        lines.append(f"hint: {hint}")
    return _with_review_alert("\n".join(lines), result.get("pending_reviews_reminder"))


_RENDERERS = {
    "view_index": _render_view_index,
    "query_concept": _render_query_concept,
    "query_entry": _render_query_entry,
    "search_entries": _render_search_entries,
    "coglib_guide": _render_guide,
    "list_libraries": _render_list_libraries,
    "bind_library": _render_bind_library,
    "rename_library": _render_rename_library,
    "write_entry": _render_write_entry,
    "manage_concept": _render_manage_concept,
}


def render_tool_result(tool_name: str, result: dict, *, is_error: bool = False) -> str:
    if is_error:
        return _render_error(result)
    renderer = _RENDERERS.get(tool_name)
    return renderer(result) if renderer else json.dumps(result, ensure_ascii=False)
