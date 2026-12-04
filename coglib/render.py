"""Render MCP text views (the AUI) from the structured tool payloads."""

import json
import re

from .contract import BOARD_TEXTS, RENDER_TEXTS, REQUIREMENTS, format_kb
from .engine import BOARD_WRITES, CONCEPT_ACTIONS, DEFAULT_PART_BYTES, ENTRY_ACTIONS, WRITE_REVIEW_GROUP_LIMIT


def _attr(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", value.replace('"', "'"))


def _concept_display_name(concept_ip: str, name: str) -> str:
    for sep in (" — ", " - ", "—"):
        if name.startswith(concept_ip + sep):
            rest = name[len(concept_ip) + len(sep):].strip()
            if rest:
                return rest
    return name


def _related_line(related: list[dict] | None) -> str | None:
    if not related:
        return None
    names = ", ".join(
        f"{concept['concept_ip']} ({_concept_display_name(concept['concept_ip'], concept['name'])})"
        for concept in related
    )
    return RENDER_TEXTS["related_concepts"].format(concepts=names)


def _group_by_target(items: list[dict], level_key: str) -> list[tuple[str, str, list[dict]]]:
    """Group downstream entries by (level, referenced entry): black before grey, then by target address."""
    groups: dict[tuple[str, str], dict[str, dict]] = {}
    for item in items:
        entries = groups.setdefault((item[level_key], item["target_ip"]), {})
        entries.setdefault(item["entry_ip"], item)
    order = sorted(groups, key=lambda key: (key[0] != "black", key[1]))
    return [(level, target, sorted(groups[level, target].values(), key=lambda item: item["entry_ip"]))
            for level, target in order]


def _append_review_context(lines: list[str], level: str, target: str, reviews: list[dict], more: int) -> None:
    if len(lines) > 1 and lines[-1] != "":
        lines.append("")
    if level == "black":
        lines.append(RENDER_TEXTS["review_black_group_heading"].format(target=target))
    else:
        lines.append(RENDER_TEXTS["review_grey_group_heading"].format(
            target=target, confidence=reviews[0]["upstream_confidence"],
        ))
        lines.append(RENDER_TEXTS["review_upstream_belief"].format(target=target, belief=reviews[0]["upstream_belief"]))
    for review in reviews:
        lines.append(RENDER_TEXTS["review_downstream_entry"].format(
            entry_ip=review["entry_ip"], confidence=review["downstream_confidence"], belief=review["downstream_belief"],
        ))
        for citation in review["citations"]:
            field_label = RENDER_TEXTS.get(f"review_field_{citation['field']}", citation["field"])
            lines.append(RENDER_TEXTS["review_citation_excerpt"].format(field=field_label, excerpt=citation["excerpt"]))
    if more:
        lines.append(RENDER_TEXTS["review_group_more"].format(count=more))


def _review_alert(
    reviews: list[dict], shown: list[dict], *, affected_pairs: set[tuple[str, str]] | None = None,
) -> str:
    if not reviews:
        return ""
    black = sum(1 for review in reviews if review.get("level") == "black")
    grey = len(reviews) - black
    lines = [f'<coglib:review_alert black="{black}" grey="{grey}">']
    expanded_levels = set()
    after_expanded = False
    for level, target, group in _group_by_target(shown, "level"):
        affected, compact = [], []
        for review in group:
            if affected_pairs is None or (review["entry_ip"], target) in affected_pairs:
                affected.append(review)
            else:
                compact.append(review)
        expanded = [review for review in affected if "downstream_belief" in review]
        if expanded:
            if affected_pairs is not None:
                expanded = expanded[:WRITE_REVIEW_GROUP_LIMIT]
            _append_review_context(lines, level, target, expanded, len(affected) - len(expanded))
            expanded_levels.add(level)
            after_expanded = True
        else:
            compact = group
        if compact:
            if after_expanded and lines[-1] != "":
                lines.append("")
                after_expanded = False
            key = f"review_{level}" + ("_multiple" if len(compact) > 1 else "")
            lines.append(RENDER_TEXTS[key].format(entries=", ".join(review["entry_ip"] for review in compact),
                                                  target=target))
    if hidden := len(reviews) - len(shown):
        if after_expanded and lines[-1] != "":
            lines.append("")
            after_expanded = False
        lines.append(RENDER_TEXTS["reviews_elsewhere"].format(count=hidden))
    if expanded_levels:
        if lines[-1] != "":
            lines.append("")
        lines.extend(RENDER_TEXTS[f"review_{level}_guidance"] for level in ("black", "grey") if level in expanded_levels)
    lines.append("</coglib:review_alert>")
    return "\n".join(lines)


def _render_list_reviews(result: dict) -> str:
    reviews = result.get("pending_reviews") or []
    return _review_alert(reviews, reviews) or RENDER_TEXTS["no_reviews"]


def _render_review_alert(reviews: list[dict]) -> str:
    return _review_alert(reviews, reviews, affected_pairs=set())


def _with_review_alert(text: str, reviews: list[dict] | None) -> str:
    alert = _render_review_alert(reviews or [])
    return f"{text}\n\n{alert}" if alert else text


def _write_review_alert(result: dict) -> str:
    reviews = result.get("pending_reviews_reminder") or []
    if not reviews:
        return ""
    affected_pairs = {
        (item["entry_ip"], item["target_ip"])
        for item in result.get("affected_references", []) if item.get("review_level") is not None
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
    return _review_alert(reviews, shown, affected_pairs=affected_pairs)


def _with_write_review_alert(text: str, result: dict) -> str:
    alert = _write_review_alert(result)
    return f"{text}\n\n{alert}" if alert else text


def _render_error(result: dict) -> str:
    lines = [RENDER_TEXTS["error_heading"].format(code=result["code"], message=result["message"])]
    details = result.get("details") or {}
    if "conflicts" in details:
        lines.append(RENDER_TEXTS["conflicts_heading"])
        for conflict in details["conflicts"]:
            sources = ", ".join(conflict["source_entry_ips"]) or RENDER_TEXTS["concept_wide_black_lock"]
            lines.append(RENDER_TEXTS["conflict"].format(sources=sources, **conflict))
    if "violations" in details:
        lines.append(RENDER_TEXTS["rewrite_violations_heading"])
        for violation in details["violations"]:
            lines.append(RENDER_TEXTS["rewrite_violation"].format(**violation))
    for key, value in details.items():
        if key not in ("conflicts", "violations"):
            display = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
            lines.append(f"- {key}: {display}")
    return "\n".join(lines)


def _folded_concept(concept: dict) -> str:
    name = _concept_display_name(concept["concept_ip"], concept["name"])
    return (
        f"- {concept['concept_ip']} — {name}: "
        f"{concept['understanding']}"
    )


def _expanded_concept_units(concept: dict) -> list[str]:
    name = _concept_display_name(concept["concept_ip"], concept["name"])
    lines = [
        f"## {concept['concept_ip']} — {name}",
        RENDER_TEXTS["understanding"].format(understanding=concept["understanding"]),
    ]
    if related := _related_line(concept.get("related_concepts")):
        lines.append(related)
    first_end = len(lines) + 1  # Heading, context and the first entry (or the empty marker).
    entries = concept["entries"]
    if not entries:
        lines.append(RENDER_TEXTS["no_beliefs"])
    for entry in entries:
        pending = RENDER_TEXTS["pending_review_suffix"] if entry.get("has_pending_reviews") else ""
        lines.append(f"- {entry['entry_ip']} [{entry['confidence']}]{pending}: {entry['belief']}")
    return ["\n".join(lines[:first_end]), *lines[first_end:]]


def _library_label(result: dict) -> tuple[str, str]:
    library_id = result["library_id"]
    name = result.get("library_name")
    return library_id, name if name is not None else RENDER_TEXTS["unnamed_library"]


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
    heading = RENDER_TEXTS["index_heading"].format(name=re.sub(r"[\r\n]+", " ", name))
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
    focus = result.get("focus", [])
    focus_key = "index_focus" if focus else "index_focus_empty"
    append(BOARD_TEXTS[focus_key].format(concept_ips=", ".join(focus)))
    if not concepts:
        append(RENDER_TEXTS["index_empty"])
    for concept in expanded:
        units = _expanded_concept_units(concept)
        whole = "\n".join(units)
        if part_bytes is None or len(whole.encode("utf-8")) <= part_bytes:
            append(whole)
        else:
            append(units[0])
            display_concept = {**concept, "name": _concept_display_name(concept["concept_ip"], concept["name"])}
            continued = BOARD_TEXTS["index_concept_continued"].format(**display_concept) + "\n"
            for entry in units[1:]:
                append(entry, "\n", continued)
    if folded:
        append(RENDER_TEXTS["folded_concepts_heading"] + "\n" + _folded_concept(folded[0]))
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
        next_part = result["part"] + 1
        key = "index_parts_more" if next_part < result["total_parts"] else "index_part_more"
        text += "\n" + BOARD_TEXTS[key].format(next_part=next_part, **result)
    return text


def _render_read_diary(result: dict) -> str:
    lines = [BOARD_TEXTS["read_diary_open"].format(**result)]
    lines.extend(f"{n}\t{line}" for n, line in enumerate(result["lines"], result["first"]))
    lines.append(BOARD_TEXTS["read_diary_close"].format())
    if "next_line" in result:
        lines.append(BOARD_TEXTS["read_diary_more"].format(**result))
    return "\n".join(lines)


def _render_board_receipt(tool: str, result: dict) -> str:
    if tool == "set_focus":
        ips = result["concept_ips"]
        key = "set_focus_receipt" if ips else "set_focus_cleared_receipt"
        return BOARD_TEXTS[key].format(concept_ips=", ".join(ips))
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
        # Capacity only at the wall: no belief count is shown.
        name = _concept_display_name(concept["concept_ip"], concept["name"])
        lines.append(RENDER_TEXTS["concept_line"].format(**{**concept, "name": name}))
        if related := _related_line(concept.get("related_concepts")):
            lines.append(f"  {related}")
    return lines


def _receipt_concept_lines(tool_name: str, result: dict) -> list[str]:
    concepts = result.get("concepts") or []
    lines = _concept_lines(concepts)
    if tool_name == "relate_concepts":
        threshold = RENDER_TEXTS["many_relations_from"]
        for concept in concepts:
            if len(concept.get("related_concepts") or []) >= threshold:
                lines.append(RENDER_TEXTS["many_relations"].format(concept_ip=concept["concept_ip"]))
        return lines
    if tool_name == "create_entry":
        receiving_ip = result["entry_ip"].partition("-")[0]
    elif tool_name in ("move_entry", "merge_concept") and result.get("address_mappings"):
        # All entries in a move or merge share a destination concept.
        mapping = result["address_mappings"][0]
        receiving_ip = mapping["to"].partition("-")[0]
        if receiving_ip == mapping["from"].partition("-")[0]:
            return lines
    else:
        return lines
    for concept in concepts:
        count = concept.get("entry_count", 0)
        if concept["concept_ip"] == receiving_ip and count >= RENDER_TEXTS["still_one_thing_from"]:
            lines.append(RENDER_TEXTS["still_one_thing"].format(concept_ip=concept["concept_ip"]))
    return lines


def _render_query_entry(result: dict) -> str:
    lines = [
        f'<coglib:beliefs view="entry" entry="{_attr(result["entry_ip"])}" '
        f'concept="{_attr(result["concept_ip"])}" confidence="{_attr(result["confidence"])}">',
        RENDER_TEXTS["belief"].format(belief=result["belief"]),
        "",
        RENDER_TEXTS["explanation_heading"],
        result["explanation"],
        "",
        RENDER_TEXTS["evidence_chain_heading"],
        result["evidence_chain"],
    ]
    outbound = result.get("outbound_references") or []
    inbound = result.get("inbound_references") or []
    if outbound or inbound:
        lines.extend(("", RENDER_TEXTS["references_heading"]))
    if outbound:
        references = []
        for ref in outbound:
            broken = RENDER_TEXTS["broken_reference_suffix"] if ref["status"] != "live" else ""
            references.append(f"@{ref['target_ip']} ({ref['field']}{broken}{_occurrences(ref)})")
        lines.append(RENDER_TEXTS["depends_on"].format(references=", ".join(references)))
    if inbound:
        references = ", ".join(f"{ref['entry_ip']} ({ref['field']}{_occurrences(ref)})" for ref in inbound)
        lines.append(RENDER_TEXTS["referenced_by"].format(references=references))
    if missing := result.get("missing_mentions"):
        lines.extend(("", RENDER_TEXTS["missing_mentions_hint"].format(mentions=", ".join(missing))))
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
        lines.append(RENDER_TEXTS["search_hit"].format(index=idx, fields=fields, **item))
        lines.append("   " + RENDER_TEXTS["belief"].format(belief=item["belief"]))
        for fragment in item.get("fragments") or []:
            lines.append(RENDER_TEXTS["search_fragment"].format(**fragment))
    if concepts := result.get("concepts"):
        lines.extend(("", RENDER_TEXTS["search_concepts_heading"]))
        for concept in concepts:
            related = _related_line(concept.get("related_concepts"))
            name = _concept_display_name(concept["concept_ip"], concept["name"])
            lines.append(f"- {concept['concept_ip']} — {name}" + (f"; {related}" if related else ""))
    if cursor is not None:
        lines.extend(("", RENDER_TEXTS["search_next_page"].format(cursor=cursor)))
    lines.append("</coglib:beliefs>")
    return "\n".join(lines)


def _render_guide(result: dict) -> str:
    example = result["epistemic_example"]
    arguments = json.dumps(example["arguments"], ensure_ascii=False, indent=2)
    sections = [
        RENDER_TEXTS["guide_heading"].format(version=result["version"]),
        result["initialize_instructions"],
    ]
    if manual := result.get("guide_manual"):
        sections.append(manual)
    sections.append(RENDER_TEXTS["guide_example"].format(context=example["context"], tool=example["tool"],
                                                         arguments=arguments))
    return "\n\n".join(sections)


def _render_list_libraries(result: dict) -> str:
    libraries = result.get("libraries") or []
    if not libraries:
        return RENDER_TEXTS["libraries_empty"]
    lines = [RENDER_TEXTS["libraries_heading"].format(count=len(libraries))]
    for row in libraries:
        if row["session_liveness"] == "online":
            state = RENDER_TEXTS["library_bound_online"]
        elif row["binding_status"] == "bound":
            state = RENDER_TEXTS["library_bound_offline"]
        else:
            state = RENDER_TEXTS["library_unbound"]
        name = row["library_name"] or RENDER_TEXTS["unnamed_library"]
        lines.append(RENDER_TEXTS["library_row"].format(name=name, state=state, **row))
    return "\n".join(lines)


def _append_duplicate_warning(lines: list[str], result: dict) -> None:
    if "duplicate_name_library_ids" in result:
        library_ids = ", ".join(result["duplicate_name_library_ids"])
        lines.append(RENDER_TEXTS["duplicate_library_note"].format(warning=result["duplicate_name_warning"],
                                                                    library_ids=library_ids))


def _render_bind_library(result: dict) -> str:
    library_id, name = _library_label(result)
    if result["status"] == "bound":
        lines = [RENDER_TEXTS["bind_bound"].format(library_id=library_id, name=name)]
    else:
        lines = [
            RENDER_TEXTS["bind_pending"].format(library_id=library_id, name=name),
            RENDER_TEXTS["bind_request_id"].format(request_id=result["request_id"]),
            result["message"],
        ]
    _append_duplicate_warning(lines, result)
    return _with_review_alert("\n".join(lines), result.get("pending_reviews_reminder"))


def _render_rename_library(result: dict) -> str:
    previous = result.get("previous_name") or RENDER_TEXTS["unnamed_library"]
    lines = [RENDER_TEXTS["rename_library"].format(previous=previous, **result)]
    _append_duplicate_warning(lines, result)
    return "\n".join(lines)


def _append_affected_references(lines: list[str], result: dict) -> None:
    if affected := [item for item in result.get("affected_references", []) if item.get("review_level") is None]:
        lines.append(RENDER_TEXTS["affected_entries_heading"])
        for _, target, entries in _group_by_target(affected, "review_level"):
            lines.append(RENDER_TEXTS["affected_entry"].format(entries=", ".join(item["entry_ip"] for item in entries),
                                                                target=target))


def _append_rewritten_references(lines: list[str], result: dict) -> None:
    if rewrites := result.get("auto_rewritten_references"):
        lines.append(RENDER_TEXTS["rewrite_references_heading"])
        for ref in rewrites:
            lines.append(
                f"- {ref['entry_ip']} ({ref['field']}): @{ref['from_ip']} -> @{ref['to_ip']} (×{ref['occurrences']})"
            )
        lines.append(result["auto_rewrite_notice"])


def _render_entry_receipt(tool_name: str, result: dict) -> str:
    lines = [RENDER_TEXTS["write_done"].format(tool=tool_name, subject=result["entry_ip"], revision=result["revision"])]
    if tool_name == "ack_review" and result.get("reason"):
        lines.append(RENDER_TEXTS["review_reaffirmed"].format(reason=result["reason"]))
    if consolidated := result.get("consolidated_entry_ips"):
        lines.append(RENDER_TEXTS["receipt_consolidated"].format(
            sources=", ".join(consolidated), target=result["entry_ip"],
        ))
    if lengths := result.get("field_lengths"):
        limits = REQUIREMENTS["writing_and_concept_rules"]["rewrite_length_preflight"]["limits_in_unicode_code_points"]
        near_limit = [
            f"{field} {lengths[field]}/{limits[field]}"
            for field in ("belief", "explanation", "evidence_chain")
            if field in lengths and lengths[field] * 5 >= limits[field] * 4
        ]
        if near_limit:
            lines.append(RENDER_TEXTS["near_limit"].format(fields=", ".join(near_limit)))
    if references := result.get("references"):
        targets = ", ".join(f"@{ref['target_ip']} ({ref['field']})" for ref in references)
        lines.append(RENDER_TEXTS["receipt_references"].format(references=targets))
    if mentions := result.get("unlinked_mentions"):
        bare = ", ".join(mentions)
        at_form = ", ".join(f"@{ip}" for ip in mentions)
        lines.append(RENDER_TEXTS["unlinked_mentions_hint"].format(mentions=bare, at_mentions=at_form))
    if missing := result.get("missing_mentions"):
        lines.append(RENDER_TEXTS["missing_mentions_hint"].format(mentions=", ".join(missing)))
    _append_rewritten_references(lines, result)
    _append_affected_references(lines, result)
    if retained := result.get("retained_fields"):
        lines.append(RENDER_TEXTS["kept_fields"].format(fields=", ".join(retained),
                                                        notice=result["retained_fields_notice"]))
    lines.extend(_receipt_concept_lines(tool_name, result))
    return _with_write_review_alert("\n".join(lines), result)


def _render_concept_receipt(tool_name: str, result: dict) -> str:
    subject = result.get("entry_ip") if tool_name == "move_entry" else result.get("concept_ip")
    if tool_name in ("relate_concepts", "unrelate_concepts"):
        lines = [RENDER_TEXTS[tool_name + "_receipt"].format(**result)]
    else:
        lines = [RENDER_TEXTS["write_done"].format(tool=tool_name, subject=subject, revision=result["revision"])]
    if mappings := result.get("address_mappings"):
        addresses = ", ".join(f"{mapping['from']} -> {mapping['to']}" for mapping in mappings)
        lines.append(RENDER_TEXTS["receipt_addresses"].format(addresses=addresses))
    _append_rewritten_references(lines, result)
    _append_affected_references(lines, result)
    if "lost_related_concepts" in result:
        lost = result["lost_related_concepts"]
        if lost:
            names = ", ".join(
                f"{concept['concept_ip']} ({_concept_display_name(concept['concept_ip'], concept['name'])})"
                for concept in lost
            )
            lines.append(RENDER_TEXTS["lost_related_concepts"].format(concepts=names))
    if duplicates := result.get("duplicate_name_concept_ips"):
        lines.append(RENDER_TEXTS["duplicate_concept_names"].format(concepts=", ".join(duplicates)))
    lines.extend(_receipt_concept_lines(tool_name, result))
    for hint in result.get("hints") or []:
        lines.append(RENDER_TEXTS["receipt_hint"].format(hint=hint))
    return _with_write_review_alert("\n".join(lines), result)


_RENDERERS = {
    "list_reviews": _render_list_reviews,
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
