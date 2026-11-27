"""Render MCP text views from the structured tool payloads."""

import json
import re


def _attr(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", value.replace('"', "'"))


def _render_review_alert(reviews: list[dict]) -> str:
    if not reviews:
        return ""
    ordered = sorted(reviews, key=lambda review: review.get("level") != "black")
    black = sum(1 for review in ordered if review.get("level") == "black")
    grey = len(ordered) - black
    lines = [f'<coglib:review_alert black="{black}" grey="{grey}">']
    for review in ordered:
        fields = "、".join(review["fields"])
        location = f"{review['entry_ip']}（{fields}）引用的 @{review['target_ip']}"
        if review.get("level") == "black":
            lines.append(f"- [黑色断链] {location} 已删除，请清理正文死引用或删除该条")
        else:
            lines.append(f"- [灰色警戒] {location} 已修订，请核对后 update 或 ack_review")
    lines.append("</coglib:review_alert>")
    return "\n".join(lines)


def _with_review_alert(text: str, reviews: list[dict] | None) -> str:
    alert = _render_review_alert(reviews or [])
    return f"{text}\n\n{alert}" if alert else text


def _render_error(result: dict) -> str:
    lines = [f"[错误 {result['code']}] {result['message']}"]
    details = result.get("details") or {}
    if "conflicts" in details:
        lines.append("冲突明细：")
        for conflict in details["conflicts"]:
            sources = "、".join(conflict["source_entry_ips"]) or "整族黑锁"
            lines.append(f"- {conflict['destination_ip']}：{conflict['kind']}（来源：{sources}）")
    if "violations" in details:
        lines.append("超长明细：")
        for violation in details["violations"]:
            lines.append(
                f"- {violation['entry_ip']}.{violation['field']}：改写后 {violation['resulting_length']} 字符"
            )
    for key, value in details.items():
        if key not in ("conflicts", "violations"):
            display = json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
            lines.append(f"- {key}：{display}")
    return "\n".join(lines)


def _family_summary(family: dict) -> str:
    return f"{family['family_ip']} ({family['entry_count']}) — {family['topic_description']}"


def _expanded_family(family: dict) -> str:
    lines = [f"## {_family_summary(family)}"]
    entries = family["entries"]
    if not entries:
        lines.append("（空族）")
    for entry in entries:
        pending = " [待复核]" if entry.get("has_pending_reviews") else ""
        lines.append(f"- {entry['entry_ip']} [{entry['confidence']}]{pending}：{entry['belief']}")
    return "\n".join(lines)


def _render_view_index(result: dict) -> str:
    library_id = _attr(result["library_id"])
    name = result.get("library_name")
    name_display = _attr(name if name is not None else "未命名")
    families = result["families"]
    if not families:
        body = "当前认知库尚无知识族，可用 manage_family 创建主题族后开始沉淀认识。"
    else:
        expanded = [family for family in families if "entries" in family]
        folded = [family for family in families if "entries" not in family]
        sections = [f"# 认知索引（共 {len(families)} 族：展开 {len(expanded)} 族，折叠 {len(folded)} 族）"]
        sections.extend(_expanded_family(family) for family in expanded)
        if folded:
            sections.append("\n".join([
                "## 折叠族（按需用 search_entries 或 query_family 读取）",
                *(f"- {_family_summary(family)}" for family in folded),
            ]))
        body = "\n\n".join(sections)
    text = (
        f'<coglib:self_beliefs view="index" id="{library_id}" name="{name_display}">\n'
        f"{body}\n</coglib:self_beliefs>"
    )
    return _with_review_alert(text, result.get("pending_reviews"))


def _render_query_family(result: dict) -> str:
    text = (
        f'<coglib:self_beliefs view="family" family="{_attr(result["family_ip"])}" count="{result["entry_count"]}">\n'
        f"{_expanded_family(result)}\n</coglib:self_beliefs>"
    )
    return _with_review_alert(text, result.get("pending_reviews"))


def _occurrences(reference: dict) -> str:
    count = reference["occurrences"]
    return f"×{count}" if count > 1 else ""


def _render_query_entry(result: dict) -> str:
    lines = [
        f'<coglib:self_beliefs view="entry" entry="{_attr(result["entry_ip"])}" '
        f'family="{_attr(result["family_ip"])}" confidence="{_attr(result["confidence"])}">',
        f"信条：{result['belief']}",
        "",
        "解说：",
        result["explanation"],
        "",
        "证据链：",
        result["evidence_chain"],
    ]
    outbound = result.get("outbound_references") or []
    inbound = result.get("inbound_references") or []
    if outbound or inbound:
        lines.extend(("", "引用关系："))
    if outbound:
        references = []
        for ref in outbound:
            broken = "·断链" if ref["status"] != "live" else ""
            references.append(f"@{ref['target_ip']}（{ref['field']}{broken}{_occurrences(ref)}）")
        lines.append(f"- 依赖上游：{'、'.join(references)}")
    if inbound:
        references = "、".join(f"{ref['entry_ip']}（{ref['field']}{_occurrences(ref)}）" for ref in inbound)
        lines.append(f"- 被下游引用：{references}")
    lines.append("</coglib:self_beliefs>")
    return _with_review_alert("\n".join(lines), result.get("pending_reviews"))


def _render_search_entries(result: dict) -> str:
    results = result.get("results") or []
    cursor = result.get("cursor")
    has_more = ' has_more="true"' if cursor is not None else ""
    lines = [f'<coglib:self_beliefs view="search" results="{len(results)}"{has_more}>']
    if not results:
        lines.append("未命中匹配条目。")
    for idx, item in enumerate(results, start=1):
        if idx > 1:
            lines.append("")
        fields = "、".join(item["matched_fields"])
        lines.append(f"{idx}. {item['entry_ip']} [{item['confidence']}]（族 {item['family_ip']}，命中：{fields}）")
        lines.append(f"   信条：{item['belief']}")
        # The structured search payload uses the existing "fragments" field.
        for snippet in item.get("snippets", item.get("fragments")) or []:
            lines.append(f"   片段：[{snippet['field']}] {snippet['text']}")
    if cursor is not None:
        lines.extend(("", f"下一页游标：{cursor}"))
    lines.append("</coglib:self_beliefs>")
    return "\n".join(lines)


def _render_guide(result: dict) -> str:
    example = result["epistemic_example"]
    arguments = json.dumps(example["arguments"], ensure_ascii=False, indent=2)
    sections = [
        f"# coglib 指南（v{result['version']}）",
        result["initialize_instructions"],
    ]
    if manual := result.get("guide_manual"):
        sections.append(manual)
    sections.append(f"## 分层写入示例（{example['context']}）\n工具：{example['tool']}\n{arguments}")
    return "\n\n".join(sections)


def _render_list_libraries(result: dict) -> str:
    libraries = result.get("libraries") or []
    if not libraries:
        return "当前工作区暂无认知库，可调用 bind_library 新建并绑定。"
    lines = [f"# 认知库目录（共 {len(libraries)} 个）"]
    for row in libraries:
        if row["session_liveness"] == "online":
            state = "已绑定·在线"
        elif row["binding_status"] == "bound":
            state = "已绑定·离线"
        else:
            state = "未绑定"
        name = row["library_name"] or "未命名"
        lines.append(f"- {row['library_id']} | {name} | {state} | 创建于 {row['created_at']}")
    return "\n".join(lines)


def _append_duplicate_warning(lines: list[str], result: dict) -> None:
    if "duplicate_name_library_ids" in result:
        library_ids = "、".join(result["duplicate_name_library_ids"])
        lines.append(f"提示：{result['duplicate_name_warning']} 同名库 ID：{library_ids}")


def _render_bind_library(result: dict) -> str:
    name = result.get("library_name") or "未命名"
    identity = f"{result['library_id']}（{name}）"
    if result["status"] == "bound":
        lines = [f"已绑定认知主体：{identity}"]
    else:
        lines = [
            f"等待接续审批：{identity}",
            f"申请编号：{result['request_id']}",
            f"说明：{result['message']}",
        ]
    _append_duplicate_warning(lines, result)
    return _with_review_alert("\n".join(lines), result.get("pending_reviews_reminder"))


def _render_rename_library(result: dict) -> str:
    previous = result.get("previous_name") or "未命名"
    lines = [f"已更名认知主体：{result['library_id']}（{previous} -> {result['library_name']}）"]
    _append_duplicate_warning(lines, result)
    return "\n".join(lines)


_FIELD_LABELS = {"belief": "信条", "explanation": "解说", "evidence_chain": "证据链"}
_REVIEW_LABELS = {"grey_updated": "灰色警戒", "black_deleted": "黑色断链", None: "级联共删"}


def _append_affected_references(lines: list[str], result: dict) -> None:
    if affected := result.get("affected_references"):
        lines.append("受影响下游：")
        for ref in affected:
            level = _REVIEW_LABELS[ref["review_level"]]
            lines.append(f"- {ref['entry_ip']}（{ref['field']}）<- @{ref['target_ip']}（{level}）")


def _render_write_entry(result: dict) -> str:
    lines = [f"已执行 write_entry({result['status']})：{result['entry_ip']}（版本 r{result['revision']}）"]
    if lengths := result.get("field_lengths"):
        fields = " / ".join(f"{label} {lengths[field]}" for field, label in _FIELD_LABELS.items() if field in lengths)
        lines.append(f"字数：{fields}")
    if references := result.get("references"):
        targets = "、".join(f"@{ref['target_ip']}（{ref['field']}）" for ref in references)
        lines.append(f"正文引用：{targets}")
    _append_affected_references(lines, result)
    if retained := result.get("retained_fields"):
        lines.append(f"保留字段（{'、'.join(retained)}）：{result['retained_fields_notice']}")
    return _with_review_alert("\n".join(lines), result.get("pending_reviews_reminder"))


def _render_manage_family(result: dict) -> str:
    lines = [f"已执行 manage_family({result['action']})（版本 r{result['revision']}）"]
    if mappings := result.get("address_mappings"):
        addresses = "、".join(f"{mapping['from']} -> {mapping['to']}" for mapping in mappings)
        lines.append(f"地址变更：{addresses}")
    if rewrites := result.get("auto_rewritten_references"):
        lines.append(f"引用自动改写（{result['auto_rewrite_notice']}）：")
        for ref in rewrites:
            lines.append(
                f"- {ref['entry_ip']}（{ref['field']}）：@{ref['from_ip']} -> @{ref['to_ip']}（×{ref['occurrences']}）"
            )
    _append_affected_references(lines, result)
    return _with_review_alert("\n".join(lines), result.get("pending_reviews_reminder"))


_RENDERERS = {
    "view_index": _render_view_index,
    "query_family": _render_query_family,
    "query_entry": _render_query_entry,
    "search_entries": _render_search_entries,
    "coglib_guide": _render_guide,
    "list_libraries": _render_list_libraries,
    "bind_library": _render_bind_library,
    "rename_library": _render_rename_library,
    "write_entry": _render_write_entry,
    "manage_family": _render_manage_family,
}


def render_tool_result(tool_name: str, result: dict, *, is_error: bool = False) -> str:
    if is_error:
        return _render_error(result)
    renderer = _RENDERERS.get(tool_name)
    return renderer(result) if renderer else json.dumps(result, ensure_ascii=False)
