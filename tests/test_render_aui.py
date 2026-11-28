"""Acceptance §VIII.9: MCP tool text views (the v2 English AUI)."""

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
BLACK_LINE = (
    "- [black] A-1 (belief, explanation) references @OLD-1, which was deleted: "
    "remove the dead reference or delete the entry"
)
GREY_LINE = "- [grey] A-1 (evidence_chain) references @NEW-1, which was revised: check it, then update or ack_review"
BLACK_ALERT = f'<coglib:review_alert black="1" grey="0">\n{BLACK_LINE}\n</coglib:review_alert>'
RELATED = [{"concept_ip": "B", "name": "样本"}, {"concept_ip": "Z", "name": "Other"}]


class RenderTests(unittest.TestCase):
    maxDiff = None

    def assert_render(self, name, payload, expected, *, is_error=False):
        before = deepcopy(payload)
        self.assertEqual(render_tool_result(name, payload, is_error=is_error), expected)
        self.assertEqual(payload, before)

    def test_view_index_empty_and_unnamed(self):
        self.assert_render(
            "view_index", {"library_id": "L-1", "library_name": None, "concepts": [], "pending_reviews": []},
            dedent("""\
                <coglib:beliefs view="index" library="unnamed" id="L-1">
                # Cognitive library unnamed (L-1)
                This library has no concepts yet. Create one with manage_concept to start.
                </coglib:beliefs>"""),
        )

    def test_view_index_expands_and_folds_concepts_with_related_and_review(self):
        empty = {"concept_ip": "Z", "name": "Other", "understanding": "其他", "entry_count": 0,
                 "related_concepts": [], "entries": []}
        folded = {"concept_ip": "B", "name": "样本", "understanding": "样本库", "entry_count": 1}
        expanded = {
            "concept_ip": "A", "name": "方法论", "understanding": "方法", "entry_count": 2,
            "related_concepts": RELATED,
            "entries": [
                {"entry_ip": "A-1", "confidence": "high", "belief": "记录反例", "has_pending_reviews": True},
                {"entry_ip": "A-2", "confidence": "low", "belief": "补充样本", "has_pending_reviews": False},
            ],
        }
        payload = {
            "library_id": "L-1", "library_name": "知衡", "concepts": [folded, expanded, empty],
            "pending_reviews": [BLACK],
        }
        expected = dedent("""\
            <coglib:beliefs view="index" library="知衡" id="L-1">
            # Cognitive library 知衡 (L-1) — 3 concepts: 2 expanded, 1 folded

            ## A — 方法论 (2 entries)
            understanding: 方法
            related: B (样本), Z (Other)
            - A-1 [high] [pending review]: 记录反例
            - A-2 [low]: 补充样本

            ## Z — Other (0 entries)
            understanding: 其他
            (no entries)

            ## Folded concepts (read with query_concept or search_entries)
            - B — 样本 (1 entry): 样本库
            </coglib:beliefs>

            """) + BLACK_ALERT
        self.assert_render("view_index", payload, expected)

    def test_view_index_character_savings(self):
        concepts = [
            {
                "concept_ip": ip, "name": f"name {ip}", "entry_count": 8, "understanding": "样本与反例",
                "related_concepts": [],
                "entries": [
                    {"entry_ip": f"{ip}-{n}", "confidence": "medium", "belief": "需要单独检查反例。",
                     "has_pending_reviews": False}
                    for n in range(1, 9)
                ],
            }
            for ip in "ABC"
        ]
        payload = {"library_id": "L-1", "library_name": "主体", "concepts": concepts, "pending_reviews": []}
        rendered = render_tool_result("view_index", payload)
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self.assertLess(len(rendered), len(raw) * 0.6)
        self.assertEqual(rendered.count("需要单独检查反例。"), 24)
        self.assertNotIn("<coglib:review_alert", rendered)
        self.assertNotIn("related:", rendered)

    def test_view_index_attribute_escaping(self):
        payload = {"library_id": "L-1", "library_name": '主"体\r\n甲\r乙\n丙', "concepts": []}
        lines = render_tool_result("view_index", payload).splitlines()
        self.assertEqual(lines[0], """<coglib:beliefs view="index" library="主'体 甲 乙 丙" id="L-1">""")
        self.assertEqual(lines[1], '# Cognitive library 主"体 甲 乙 丙 (L-1)')
        self.assertEqual(len(lines), 4)
        self.assertEqual(payload["library_name"], '主"体\r\n甲\r乙\n丙')

    def test_query_concept_normal_empty_and_pending_reviews(self):
        concept = {
            "concept_ip": "A", "name": "Method", "understanding": "How I test claims.", "entry_count": 1,
            "related_concepts": RELATED[:1],
            "entries": [{"entry_ip": "A-1", "confidence": "medium", "belief": "Look for counterexamples.",
                         "has_pending_reviews": False}],
            "pending_reviews": [GREY],
        }
        self.assert_render("query_concept", concept, dedent("""\
            <coglib:beliefs view="concept" concept="A" count="1">
            ## A — Method (1 entry)
            understanding: How I test claims.
            related: B (样本)
            - A-1 [medium]: Look for counterexamples.
            </coglib:beliefs>

            <coglib:review_alert black="0" grey="1">
            """) + GREY_LINE + "\n</coglib:review_alert>")
        empty = concept | {"entry_count": 0, "entries": [], "related_concepts": [], "pending_reviews": []}
        self.assert_render("query_concept", empty, dedent("""\
            <coglib:beliefs view="concept" concept="A" count="0">
            ## A — Method (0 entries)
            understanding: How I test claims.
            (no entries)
            </coglib:beliefs>"""))

    def test_query_entry_preserves_prose_references_and_focal_concept(self):
        payload = {
            "entry_ip": "A-1", "concept_ip": "A", "belief": "信念", "confidence": "high",
            "explanation": "第一行\n第二行", "evidence_chain": "index: x.md",
            "outbound_references": [
                {"entry_ip": "A-1", "target_ip": "B-1", "field": "belief", "occurrences": 1, "status": "live"},
                {"entry_ip": "A-1", "target_ip": "OLD-1", "field": "explanation", "occurrences": 2, "status": "black"},
            ],
            "inbound_references": [
                {"entry_ip": "C-1", "target_ip": "A-1", "field": "evidence_chain", "occurrences": 3, "status": "live"},
            ],
            "concepts": [{"concept_ip": "A", "name": "方法论", "related_concepts": RELATED}],
            "pending_reviews": [BLACK],
        }
        self.assert_render("query_entry", payload, dedent("""\
            <coglib:beliefs view="entry" entry="A-1" concept="A" confidence="high">
            belief: 信念

            explanation:
            第一行
            第二行

            evidence_chain:
            index: x.md

            references:
            - depends on: @B-1 (belief), @OLD-1 (explanation, broken ×2)
            - referenced by: C-1 (evidence_chain ×3)

            concept A — 方法论
              related: B (样本), Z (Other)
            </coglib:beliefs>

            """) + BLACK_ALERT)
        bare = payload | {"outbound_references": [], "inbound_references": [], "pending_reviews": [],
                          "concepts": [{"concept_ip": "A", "name": "方法论", "related_concepts": []}]}
        rendered = render_tool_result("query_entry", bare)
        self.assertNotIn("references:", rendered)
        self.assertNotIn("related:", rendered)
        self.assertIn("concept A — 方法论\n</coglib:beliefs>", rendered)

    def test_search_entries_empty(self):
        self.assert_render("search_entries", {"results": [], "concepts": [], "cursor": None}, dedent("""\
            <coglib:beliefs view="search" results="0">
            No matching entries.
            </coglib:beliefs>"""))

    def test_search_entries_fragments_concepts_and_cursor(self):
        payload = {
            "results": [
                {"entry_ip": "A-1", "concept_ip": "A", "belief": "First", "confidence": "high",
                 "matched_fields": ["belief", "explanation"],
                 "fragments": [{"field": "explanation", "text": "…needle…"}]},
                {"entry_ip": "B-2", "concept_ip": "B", "belief": "Second", "confidence": "low",
                 "matched_fields": ["name"], "fragments": []},
            ],
            "concepts": [
                {"concept_ip": "A", "name": "Alpha", "related_concepts": [{"concept_ip": "B", "name": "Beta"}]},
                {"concept_ip": "B", "name": "Beta", "related_concepts": []},
            ],
            "cursor": "CURSOR",
        }
        self.assert_render("search_entries", payload, dedent("""\
            <coglib:beliefs view="search" results="2" has_more="true">
            1. A-1 [high] (concept A; matched: belief, explanation)
               belief: First
               fragment [explanation]: …needle…

            2. B-2 [low] (concept B; matched: name)
               belief: Second

            concepts in these results:
            - A — Alpha; related: B (Beta)
            - B — Beta

            next page cursor: CURSOR
            </coglib:beliefs>"""))

    def test_coglib_guide(self):
        payload = contract.build_guide_payload()
        rendered = render_tool_result("coglib_guide", payload)
        arguments = json.dumps(payload["epistemic_example"]["arguments"], ensure_ascii=False, indent=2)
        self.assertEqual(rendered, "\n\n".join([
            "# coglib guide (v2.0.0)", payload["initialize_instructions"], payload["guide_manual"],
            f"## Layered write example ({payload['epistemic_example']['context']})\ntool: write_entry\n{arguments}",
        ]))

    def test_list_libraries_empty_and_binding_states(self):
        self.assert_render("list_libraries", {"libraries": []},
                           "No libraries in this workspace yet; call bind_library to create and bind one.")
        rows = [
            {"library_id": "L-1", "library_name": "知衡", "binding_status": "bound", "session_liveness": "online",
             "created_at": "T1"},
            {"library_id": "L-2", "library_name": None, "binding_status": "bound", "session_liveness": "offline",
             "created_at": "T2"},
            {"library_id": "L-3", "library_name": "Free", "binding_status": "unbound", "session_liveness": None,
             "created_at": "T3"},
        ]
        self.assert_render("list_libraries", {"libraries": rows}, dedent("""\
            # Libraries (3)
            - L-1 | 知衡 | bound, online | created T1
            - L-2 | unnamed | bound, offline | created T2
            - L-3 | Free | unbound | created T3"""))

    def test_bind_library_bound_pending_and_replay(self):
        bound = {"status": "bound", "library_id": "L-1", "library_name": None}
        self.assert_render("bind_library", bound, "Bound to library L-1 (unnamed).")
        self.assert_render("bind_library", bound | {
            "library_name": "知衡", "status": "pending_approval", "request_id": "R-1", "message": "Please approve.",
        }, "Waiting for takeover approval: L-1 (知衡)\nrequest_id: R-1\nPlease approve.")
        self.assert_render("bind_library", bound | {
            "library_name": "知衡", "duplicate_name_library_ids": ["L-2", "L-3"],
            "duplicate_name_warning": "Same name.", "pending_reviews_reminder": [BLACK],
        }, f"Bound to library L-1 (知衡).\nnote: Same name. Libraries with this name: L-2, L-3\n\n{BLACK_ALERT}")

    def test_rename_library_with_and_without_prior_name_or_duplicates(self):
        receipt = {"status": "renamed", "library_id": "L-1", "previous_name": None, "library_name": "新"}
        self.assert_render("rename_library", receipt, "Renamed library L-1: unnamed -> 新")
        self.assert_render("rename_library", receipt | {
            "previous_name": "旧", "duplicate_name_library_ids": ["L-2"], "duplicate_name_warning": "Same name.",
        }, "Renamed library L-1: 旧 -> 新\nnote: Same name. Libraries with this name: L-2")

    def test_write_entry_full_receipt_and_stable_black_before_grey_order(self):
        receipt = {
            "entry_ip": "A-1", "status": "update", "revision": 5,
            "field_lengths": {"belief": 4, "explanation": 10, "evidence_chain": 3},
            "references": [{"target_ip": "B-1", "field": "belief", "occurrences": 1, "status": "live"},
                           {"target_ip": "C-2", "field": "explanation", "occurrences": 1, "status": "live"}],
            "affected_references": [
                {"entry_ip": "D-1", "target_ip": "A-1", "field": "belief", "occurrences": 1,
                 "review_level": "grey_updated"},
                {"entry_ip": "E-1", "target_ip": "A-1", "field": "explanation", "occurrences": 1,
                 "review_level": "black_deleted"},
                {"entry_ip": "F-1", "target_ip": "A-1", "field": "belief", "occurrences": 1, "review_level": None},
            ],
            "retained_fields": ["explanation", "evidence_chain"],
            "retained_fields_notice": "Check them.",
            "concepts": [{"concept_ip": "A", "name": "Method", "related_concepts": RELATED[:1]}],
            "pending_reviews_reminder": [GREY, BLACK],
        }
        self.assert_render("write_entry", receipt, dedent(f"""\
            write_entry(update) A-1 done (revision r5)
            lengths: belief 4 / explanation 10 / evidence_chain 3
            references: @B-1 (belief), @C-2 (explanation)
            downstream entries affected:
            - D-1 (belief) <- @A-1 (grey review)
            - E-1 (explanation) <- @A-1 (black link)
            - F-1 (belief) <- @A-1 (co-deleted)
            kept fields (explanation, evidence_chain): Check them.
            concept A — Method
              related: B (样本)

            <coglib:review_alert black="1" grey="1">
            {BLACK_LINE}
            {GREY_LINE}
            </coglib:review_alert>"""))

    def test_write_entry_omits_empty_fields_and_clean_review_alert(self):
        self.assert_render("write_entry", {"entry_ip": "A-1", "status": "ack_review", "revision": 3},
                           "write_entry(ack_review) A-1 done (revision r3)")
        self.assert_render("write_entry", {
            "entry_ip": "A-1", "status": "delete", "revision": 4, "affected_references": [],
            "concepts": [{"concept_ip": "A", "name": "Method", "related_concepts": []}], "pending_reviews_reminder": [],
        }, "write_entry(delete) A-1 done (revision r4)\nconcept A — Method")

    def test_manage_concept_move_receipt(self):
        receipt = deepcopy(contract._CONTRACT["auto_rewrite_notice_example"]) | {
            "concepts": [{"concept_ip": "VALIDATION", "name": "Validation", "related_concepts": []}],
        }
        self.assert_render("manage_concept", receipt, dedent(f"""\
            manage_concept(move_entry) done (revision r13)
            addresses: FRUIT-1 -> VALIDATION-3
            references rewritten in other entries:
            - SUMMARY-2 (explanation): @FRUIT-1 -> @VALIDATION-3 (×1)
            {receipt["auto_rewrite_notice"]}
            concept VALIDATION — Validation"""))

    def test_manage_concept_differentiate_receipt_with_links_and_hints(self):
        receipt = {
            "action": "differentiate", "revision": 7,
            "address_mappings": [{"from": "FRUIT-3", "to": "CITRUS-3"}],
            "duplicate_name_concept_ips": ["SOUR"],
            "concepts": [
                {"concept_ip": "FRUIT", "name": "Fruit", "related_concepts": [{"concept_ip": "CITRUS", "name": "Citrus"}]},
                {"concept_ip": "CITRUS", "name": "Citrus", "related_concepts": [{"concept_ip": "FRUIT", "name": "Fruit"}]},
            ],
            "hints": ["First hint.", "Second hint."],
        }
        self.assert_render("manage_concept", receipt, dedent("""\
            manage_concept(differentiate) done (revision r7)
            addresses: FRUIT-3 -> CITRUS-3
            same name as: SOUR
            concept FRUIT — Fruit
              related: CITRUS (Citrus)
            concept CITRUS — Citrus
              related: FRUIT (Fruit)
            hint: First hint.
            hint: Second hint."""))

    def test_manage_concept_cascade_receipt(self):
        receipt = {
            "action": "delete", "revision": 9,
            "affected_references": [
                {"entry_ip": "B-1", "target_ip": "A-1", "field": "belief", "occurrences": 1,
                 "review_level": "black_deleted"},
            ],
            "lost_related_concepts": [{"concept_ip": "C", "name": "Cousin"}],
            "pending_reviews_reminder": [BLACK],
        }
        self.assert_render("manage_concept", receipt, dedent("""\
            manage_concept(delete) done (revision r9)
            downstream entries affected:
            - B-1 (belief) <- @A-1 (black link)
            lost related concepts: C (Cousin)

            """) + BLACK_ALERT)
        self.assert_render("manage_concept", {"action": "delete", "revision": 2, "affected_references": [],
                                              "lost_related_concepts": []},
                           "manage_concept(delete) done (revision r2)")

    def test_invalid_argument_error_and_generic_details(self):
        payload = contract.error("INVALID_ARGUMENT", field="arguments.entry_ip", reason="bad",
                                 extra={"k": ["v"]}).to_payload()
        self.assert_render("query_entry", payload, "\n".join([
            f"[error INVALID_ARGUMENT] {payload['message']}",
            "- field: arguments.entry_ip", "- reason: bad", '- extra: {"k": ["v"]}',
        ]), is_error=True)

    def test_relocation_conflict_error(self):
        payload = contract.error("RELOCATION_CONFLICT", conflicts=[
            {"kind": "occupied", "destination_ip": "B-1", "source_entry_ips": ["A-1"]},
            {"kind": "black_locked", "destination_ip": "B-2", "source_entry_ips": []},
        ]).to_payload()
        self.assert_render("manage_concept", payload, "\n".join([
            f"[error RELOCATION_CONFLICT] {payload['message']}", "conflicts:",
            "- B-1: occupied (from: A-1)", "- B-2: black_locked (from: concept-wide black lock)",
        ]), is_error=True)

    def test_rewrite_exceeds_limit_error(self):
        payload = contract.error("REWRITE_EXCEEDS_LIMIT", violations=[
            {"entry_ip": "A-1", "field": "belief", "resulting_length": 1001},
        ]).to_payload()
        self.assert_render("manage_concept", payload, "\n".join([
            f"[error REWRITE_EXCEEDS_LIMIT] {payload['message']}", "over-length fields:",
            "- A-1.belief: 1001 characters after rewriting",
        ]), is_error=True)

    def test_concept_full_error_carries_the_deepening_guidance(self):
        payload = contract.error("CONCEPT_FULL", concept_ip="A").to_payload()
        rendered = render_tool_result("write_entry", payload, is_error=True)
        self.assertIn("Consider deepening it first", rendered)
        self.assertIn("differentiate that part", rendered)
        self.assertTrue(rendered.endswith("- concept_ip: A"))

    def test_unknown_tool_falls_back_to_json(self):
        self.assert_render("unknown", {"key": "值"}, '{"key": "值"}')


if __name__ == "__main__":
    unittest.main()
