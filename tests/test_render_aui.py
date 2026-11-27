"""Acceptance §VIII.9: MCP tool text views."""

from copy import deepcopy
import json
from textwrap import dedent
import unittest

from coglib import contract
from coglib.render import render_tool_result


BLACK = {
    "entry_ip": "A-1", "fields": ["belief", "explanation"], "target_ip": "OLD-1",
    "event": "deleted", "level": "black",
}
GREY = {
    "entry_ip": "A-1", "fields": ["evidence_chain"], "target_ip": "NEW-1",
    "event": "updated", "level": "grey",
}
BLACK_ALERT = (
    '<coglib:review_alert black="1" grey="0">\n'
    "- [黑色断链] A-1（belief、explanation）引用的 @OLD-1 已删除，请清理正文死引用或删除该条\n"
    "</coglib:review_alert>"
)


class RenderTests(unittest.TestCase):
    def assert_render(self, name, payload, expected, *, is_error=False):
        before = deepcopy(payload)
        self.assertEqual(render_tool_result(name, payload, is_error=is_error), expected)
        self.assertEqual(payload, before)

    def test_view_index_empty_and_unnamed(self):
        self.assert_render(
            "view_index", {"library_id": "L-1", "library_name": None, "families": [], "pending_reviews": []},
            dedent("""\
                <coglib:self_beliefs view="index" id="L-1" name="未命名">
                当前认知库尚无知识族，可用 manage_family 创建主题族后开始沉淀认识。
                </coglib:self_beliefs>"""),
        )

    def test_view_index_expands_and_folds_families_with_review(self):
        empty = {"family_ip": "Z", "topic_description": "其他", "entry_count": 0, "entries": []}
        folded = {"family_ip": "B", "topic_description": "样本", "entry_count": 2}
        expanded = {
            "family_ip": "A", "topic_description": "方法", "entry_count": 2,
            "entries": [
                {"entry_ip": "A-1", "confidence": "高", "belief": "记录反例", "has_pending_reviews": True},
                {"entry_ip": "A-2", "confidence": "低", "belief": "补充样本", "has_pending_reviews": False},
            ],
        }
        payload = {
            "library_id": "L-1", "library_name": "观察主体", "families": [folded, expanded, empty],
            "pending_reviews": [BLACK],
        }
        expected = dedent("""\
            <coglib:self_beliefs view="index" id="L-1" name="观察主体">
            # 认知索引（共 3 族：展开 2 族，折叠 1 族）

            ## A (2) — 方法
            - A-1 [高] [待复核]：记录反例
            - A-2 [低]：补充样本

            ## Z (0) — 其他
            （空族）

            ## 折叠族（按需用 search_entries 或 query_family 读取）
            - B (2) — 样本
            </coglib:self_beliefs>""")
        self.assert_render("view_index", payload, f"{expected}\n\n{BLACK_ALERT}")
        self.assertNotIn("has_pending_reviews", render_tool_result("view_index", payload))

    def test_view_index_character_savings(self):
        families = [
            {
                "family_ip": ip, "entry_count": 8, "topic_description": "样本与反例",
                "entries": [
                    {"entry_ip": f"{ip}-{n}", "confidence": "中", "belief": "需要单独检查反例。",
                     "has_pending_reviews": False}
                    for n in range(1, 9)
                ],
            }
            for ip in "ABC"
        ]
        payload = {"library_id": "L-1", "library_name": "主体", "families": families, "pending_reviews": []}
        rendered = render_tool_result("view_index", payload)
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.assertLess(len(rendered), len(raw) * 0.6)
        self.assertEqual(rendered.count("需要单独检查反例。"), 24)
        self.assertNotIn("<coglib:review_alert", rendered)

    def test_view_index_attribute_escaping(self):
        payload = {"library_id": "L-1", "library_name": '主"体\r\n甲\r乙\n丙', "families": []}
        lines = render_tool_result("view_index", payload).splitlines()
        self.assertEqual(lines[0], """<coglib:self_beliefs view="index" id="L-1" name="主'体 甲 乙 丙">""")
        self.assertEqual(len(lines), 3)
        self.assertEqual(payload["library_name"], '主"体\r\n甲\r乙\n丙')

    def test_query_family_normal_empty_and_pending_reviews(self):
        family = {"family_ip": "A", "entry_count": 1, "topic_description": "方法", "entries": [
            {"entry_ip": "A-1", "confidence": "高", "belief": "记录反例"},
        ], "pending_reviews": []}
        expected = (
            '<coglib:self_beliefs view="family" family="A" count="1">\n'
            "## A (1) — 方法\n- A-1 [高]：记录反例\n</coglib:self_beliefs>"
        )
        self.assert_render("query_family", family, expected)
        self.assert_render("query_family", family | {"entry_count": 0, "entries": []}, (
            '<coglib:self_beliefs view="family" family="A" count="0">\n'
            "## A (0) — 方法\n（空族）\n</coglib:self_beliefs>"
        ))
        pending = family | {"entries": [family["entries"][0] | {"has_pending_reviews": True}], "pending_reviews": [BLACK]}
        self.assert_render("query_family", pending, f"{expected.replace('[高]', '[高] [待复核]')}\n\n{BLACK_ALERT}")

    def test_query_entry_preserves_prose_and_reference_relationships(self):
        payload = {
            "entry_ip": "A-1", "family_ip": "A", "confidence": "高", "belief": "记录反例",
            "explanation": "第一行\n第二行", "evidence_chain": "记录一\n\n记录二",
        }
        prose = dedent("""\
            <coglib:self_beliefs view="entry" entry="A-1" family="A" confidence="高">
            信条：记录反例

            解说：
            第一行
            第二行

            证据链：
            记录一

            记录二""")
        self.assert_render("query_entry", payload, f"{prose}\n</coglib:self_beliefs>")
        payload.update(
            outbound_references=[
                {"entry_ip": "A-1", "target_ip": "NEW-1", "field": "belief", "occurrences": 1, "status": "live"},
                {"entry_ip": "A-1", "target_ip": "OLD-1", "field": "explanation", "occurrences": 2, "status": "black"},
            ],
            inbound_references=[
                {"entry_ip": "B-1", "target_ip": "A-1", "field": "evidence_chain", "occurrences": 3, "status": "live"},
                {"entry_ip": "B-2", "target_ip": "A-1", "field": "belief", "occurrences": 1, "status": "live"},
            ],
            pending_reviews=[BLACK],
        )
        self.assert_render(
            "query_entry", payload,
            f"{prose}\n\n引用关系：\n"
            "- 依赖上游：@NEW-1（belief）、@OLD-1（explanation·断链×2）\n"
            "- 被下游引用：B-1（evidence_chain×3）、B-2（belief）\n"
            f"</coglib:self_beliefs>\n\n{BLACK_ALERT}",
        )

    def test_search_entries_empty(self):
        self.assert_render("search_entries", {"results": [], "cursor": None}, (
            '<coglib:self_beliefs view="search" results="0">\n未命中匹配条目。\n</coglib:self_beliefs>'
        ))

    def test_search_entries_snippets_fragments_and_cursor(self):
        cursor = "signed+/opaque_游标=="
        items = [
            {"entry_ip": "A-1", "family_ip": "A", "confidence": "高", "belief": "完整信条",
             "matched_fields": ["belief", "explanation"], "snippets": [{"field": "explanation", "text": "…样本…"}]},
            {"entry_ip": "B-2", "family_ip": "B", "confidence": "低", "belief": "待验证",
             "matched_fields": ["evidence_chain"],
             "fragments": [{"field": "evidence_chain", "text": "记录索引"}]},
        ]
        self.assert_render("search_entries", {"results": items, "cursor": cursor}, dedent(f"""\
            <coglib:self_beliefs view="search" results="2" has_more="true">
            1. A-1 [高]（族 A，命中：belief、explanation）
               信条：完整信条
               片段：[explanation] …样本…

            2. B-2 [低]（族 B，命中：evidence_chain）
               信条：待验证
               片段：[evidence_chain] 记录索引

            下一页游标：{cursor}
            </coglib:self_beliefs>"""))

    def test_coglib_guide(self):
        payload = contract.build_guide_payload()
        example = payload["epistemic_example"]
        rendered = render_tool_result("coglib_guide", payload)
        prose, arguments = rendered.split(f"工具：{example['tool']}\n", 1)
        self.assertEqual(
            prose,
            f"# coglib 指南（v1.2.0）\n\n{payload['initialize_instructions']}\n\n"
            f"{payload['guide_manual']}\n\n"
            f"## 分层写入示例（{example['context']}）\n",
        )
        self.assertEqual(arguments, json.dumps(example["arguments"], ensure_ascii=False, indent=2))
        self.assertNotIn(r"\n", rendered)

    def test_list_libraries_empty_and_binding_states(self):
        self.assert_render("list_libraries", {"libraries": []}, "当前工作区暂无认知库，可调用 bind_library 新建并绑定。")
        rows = [
            {"library_id": "L-1", "library_name": "观察", "created_at": "t1",
             "session_liveness": "online", "binding_status": "bound"},
            {"library_id": "L-2", "library_name": None, "created_at": "t2",
             "session_liveness": "offline", "binding_status": "bound"},
            {"library_id": "L-3", "library_name": "研究", "created_at": "t3",
             "session_liveness": None, "binding_status": "unbound"},
        ]
        self.assert_render("list_libraries", {"libraries": rows}, dedent("""\
            # 认知库目录（共 3 个）
            - L-1 | 观察 | 已绑定·在线 | 创建于 t1
            - L-2 | 未命名 | 已绑定·离线 | 创建于 t2
            - L-3 | 研究 | 未绑定 | 创建于 t3"""))

    def test_bind_library_bound_pending_and_replay(self):
        bound = {"status": "bound", "library_id": "L-1", "library_name": None}
        self.assert_render("bind_library", bound, "已绑定认知主体：L-1（未命名）")
        self.assert_render("bind_library", bound | {
            "library_name": "主体", "status": "pending_approval", "request_id": "R-1", "message": "请审批。",
        }, "等待接续审批：L-1（主体）\n申请编号：R-1\n说明：请审批。")
        self.assert_render("bind_library", bound | {
            "library_name": "主体", "duplicate_name_library_ids": ["L-2", "L-3"],
            "duplicate_name_warning": "存在同名库。", "pending_reviews_reminder": [BLACK],
        }, f"已绑定认知主体：L-1（主体）\n提示：存在同名库。 同名库 ID：L-2、L-3\n\n{BLACK_ALERT}")

    def test_rename_library_with_and_without_prior_name_or_duplicates(self):
        receipt = {"status": "renamed", "library_id": "L-1", "library_name": "新名称", "previous_name": None}
        self.assert_render("rename_library", receipt, "已更名认知主体：L-1（未命名 -> 新名称）")
        self.assert_render("rename_library", receipt | {
            "previous_name": "原名称", "duplicate_name_library_ids": ["L-2"], "duplicate_name_warning": "存在同名库。",
        }, "已更名认知主体：L-1（原名称 -> 新名称）\n提示：存在同名库。 同名库 ID：L-2")

    def test_write_entry_full_receipt_and_stable_black_before_grey_order(self):
        payload = {
            "status": "update", "entry_ip": "NEW-1", "revision": 7,
            "field_lengths": {"evidence_chain": 9, "belief": 3, "explanation": 10},
            "references": [{"target_ip": "SRC-1", "field": "explanation"}, {"target_ip": "SRC-2", "field": "belief"}],
            "affected_references": [
                {"entry_ip": "A-1", "field": "evidence_chain", "target_ip": "NEW-1", "review_level": "grey_updated"},
            ],
            "retained_fields": ["explanation", "evidence_chain"], "retained_fields_notice": "请核对原有依据。",
            "pending_reviews_reminder": [GREY, BLACK, GREY | {"entry_ip": "B-1"}, BLACK | {"entry_ip": "C-1"}],
        }
        self.assert_render("write_entry", payload, dedent("""\
            已执行 write_entry(update)：NEW-1（版本 r7）
            字数：信条 3 / 解说 10 / 证据链 9
            正文引用：@SRC-1（explanation）、@SRC-2（belief）
            受影响下游：
            - A-1（evidence_chain）<- @NEW-1（灰色警戒）
            保留字段（explanation、evidence_chain）：请核对原有依据。

            <coglib:review_alert black="2" grey="2">
            - [黑色断链] A-1（belief、explanation）引用的 @OLD-1 已删除，请清理正文死引用或删除该条
            - [黑色断链] C-1（belief、explanation）引用的 @OLD-1 已删除，请清理正文死引用或删除该条
            - [灰色警戒] A-1（evidence_chain）引用的 @NEW-1 已修订，请核对后 update 或 ack_review
            - [灰色警戒] B-1（evidence_chain）引用的 @NEW-1 已修订，请核对后 update 或 ack_review
            </coglib:review_alert>"""))

    def test_write_entry_omits_empty_fields_and_clean_review_alert(self):
        self.assert_render("write_entry", {
            "status": "create", "entry_ip": "A-1", "revision": 3, "field_lengths": {"belief": 3},
            "references": [], "affected_references": [], "retained_fields": [], "pending_reviews_reminder": [],
        }, "已执行 write_entry(create)：A-1（版本 r3）\n字数：信条 3")

    def test_manage_family_move_receipt(self):
        self.assert_render("manage_family", {
            "action": "rename", "revision": 8,
            "address_mappings": [{"from": "A-1", "to": "B-1"}, {"from": "A-2", "to": "B-2"}],
            "auto_rewritten_references": [
                {"entry_ip": "C-1", "field": "belief", "from_ip": "A-1", "to_ip": "B-1", "occurrences": 2},
            ],
            "auto_rewrite_notice": "已同步活引用。", "pending_reviews_reminder": [],
        }, dedent("""\
            已执行 manage_family(rename)（版本 r8）
            地址变更：A-1 -> B-1、A-2 -> B-2
            引用自动改写（已同步活引用。）：
            - C-1（belief）：@A-1 -> @B-1（×2）"""))

    def test_manage_family_cascade_receipt(self):
        self.assert_render("manage_family", {
            "action": "delete", "revision": 9, "affected_references": [
                {"entry_ip": "A-1", "field": "belief", "target_ip": "OLD-1", "review_level": "black_deleted"},
                {"entry_ip": "OLD-2", "field": "explanation", "target_ip": "OLD-1", "review_level": None},
            ], "pending_reviews_reminder": [BLACK],
        }, "已执行 manage_family(delete)（版本 r9）\n受影响下游：\n"
           "- A-1（belief）<- @OLD-1（黑色断链）\n"
           f"- OLD-2（explanation）<- @OLD-1（级联共删）\n\n{BLACK_ALERT}")

    def test_invalid_argument_error_and_generic_details(self):
        self.assert_render("", {"code": "INVALID_ARGUMENT", "message": "请修正参数。", "details": {
            "field": "arguments.entry_ip", "limit": 10, "fields": ["条目"], "context": {"名称": "主体"},
        }}, '[错误 INVALID_ARGUMENT] 请修正参数。\n- field：arguments.entry_ip\n- limit：10\n'
            '- fields：["条目"]\n- context：{"名称": "主体"}', is_error=True)
        self.assert_render("view_index", {"code": "BINDING_REQUIRED", "message": "请先绑定。", "details": {}},
                           "[错误 BINDING_REQUIRED] 请先绑定。", is_error=True)

    def test_relocation_conflict_error(self):
        self.assert_render("manage_family", {"code": "RELOCATION_CONFLICT", "message": "地址冲突。", "details": {
            "conflicts": [
                {"destination_ip": "B-1", "kind": "batch_duplicate", "source_entry_ips": ["A-1", "A-2"]},
                {"destination_ip": "B-2", "kind": "black_locked", "source_entry_ips": []},
            ],
        }}, "[错误 RELOCATION_CONFLICT] 地址冲突。\n冲突明细：\n"
            "- B-1：batch_duplicate（来源：A-1、A-2）\n- B-2：black_locked（来源：整族黑锁）", is_error=True)

    def test_rewrite_exceeds_limit_error(self):
        self.assert_render("manage_family", {"code": "REWRITE_EXCEEDS_LIMIT", "message": "改写超长。", "details": {
            "violations": [
                {"entry_ip": "A-1", "field": "belief", "resulting_length": 1001},
                {"entry_ip": "A-2", "field": "explanation", "resulting_length": 6001},
            ],
        }}, "[错误 REWRITE_EXCEEDS_LIMIT] 改写超长。\n超长明细：\n"
            "- A-1.belief：改写后 1001 字符\n- A-2.explanation：改写后 6001 字符", is_error=True)

    def test_unknown_tool_falls_back_to_json(self):
        self.assert_render("unknown", {"utterance": "主体", "enabled": True}, '{"utterance": "主体", "enabled": true}')
