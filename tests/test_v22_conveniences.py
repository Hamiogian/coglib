"""Acceptance tests for v2.2 conveniences."""

import base64
import hashlib
import json
import subprocess

from coglib import store
from coglib.engine import LibraryEngine
from coglib.render import render_tool_result
from tests import CONTRACT, MCP, EngineTestCase, IsolatedTestCase, db_rows

TEXTS = CONTRACT["render_texts"]
REASONS = CONTRACT["error_contract"]["invalid_argument_reasons"]


class SingleEntryTests(EngineTestCase):
    def test_missing_fields_example_is_specific_to_create_entry(self):
        bad_args = {"entry_ip": "A-2", "belief": "incomplete"}
        reason = REASONS["missing_with_example"].format(fields="confidence, explanation, evidence_chain",
                    example=json.dumps(CONTRACT["epistemic_example"]["arguments"], ensure_ascii=False))
        self.assertEqual(self.assert_error("INVALID_ARGUMENT", self.engine.mutate, "create_entry", bad_args),
                         {"field": "arguments", "reason": reason})
        self.assertEqual(self.assert_error("INVALID_ARGUMENT", self.engine.mutate, "update_entry", {})["reason"],
                         REASONS["missing"].format(fields="entry_ip"))


class StoredCursorTests(EngineTestCase):
    def setUp(self):
        super().setUp()
        self.concept("A")
        for number in (1, 2):
            self.create(f"A-{number}", belief="x" * 300)

    def test_search_prunes_in_creation_order_and_reopens(self):
        issued = [self.engine.search_entries("x" * n, limit=1)["cursor"] for n in range(1, 258)]
        self.assertEqual(db_rows(self.path, "SELECT token FROM cursors ORDER BY created_seq"),
                         [(token,) for token in issued[1:]])
        reopened = LibraryEngine(self.path, self.engine.library_id)
        self.assert_error("INVALID_CURSOR", reopened.search_entries, "x", limit=1, cursor=issued[0])
        page = reopened.search_entries("xx", limit=1, cursor=issued[1])
        self.assertEqual([row["entry_ip"] for row in page["results"]], ["A-2"])
        self.assertEqual(reopened.search_entries("x", limit=1)["cursor"], issued[0])

    def test_collision_extends_token_and_preserves_both_bindings(self):
        first = self.engine.search_entries("x", limit=1)["cursor"]
        other = self.engine.search_entries("xx", limit=1)["cursor"]
        first_tail = self.engine.search_entries("x", limit=1, cursor=first)
        other_tail = self.engine.search_entries("xx", limit=1, cursor=other)
        with store.transaction(self.path, write=True) as db:
            db.execute("DELETE FROM cursors WHERE token = ?", (first,))
            db.execute("UPDATE cursors SET token = ? WHERE token = ?", (first, other))
        extended = self.engine.search_entries("x", limit=1)["cursor"]
        self.assertTrue(extended.startswith(first))
        self.assertGreater(len(extended), len(first))
        self.assertEqual(self.engine.search_entries("x", limit=1, cursor=extended), first_tail)
        self.assertEqual(self.engine.search_entries("xx", limit=1, cursor=first), other_tail)
        self.assert_error("STALE_CURSOR", self.engine.search_entries, "x", limit=1, cursor=first)
        with store.transaction(self.path, write=True) as db:
            db.execute("DELETE FROM cursors WHERE token = ?", (first,))
        self.assertEqual(self.engine.search_entries("x", limit=1)["cursor"], extended)

    def test_unknown_blank_and_legacy_tokens_are_invalid(self):
        token = self.engine.search_entries("x", limit=1)["cursor"]
        (body,), = db_rows(self.path, "SELECT body FROM cursors WHERE token = ?", (token,))
        body = body.encode("ascii")
        legacy = base64.urlsafe_b64encode(hashlib.sha256(body).digest() + body).decode("ascii").rstrip("=")
        other_path = self.workspace / "other.db"
        store.init_library_db(other_path, "OTHER", None)
        other = LibraryEngine(other_path, "OTHER")
        for engine, invalid in ((other, token), (self.engine, legacy), (self.engine, ""), (self.engine, "  ")):
            with self.subTest(token=invalid):
                self.assert_error("INVALID_CURSOR", engine.search_entries, "x", limit=1, cursor=invalid)
                self.assert_error("INVALID_CURSOR", engine.view_index, cursor=invalid)


class RelationTests(EngineTestCase):
    def relation(self, tool, first, second, **fields):
        return self.engine.mutate(tool, {"concept_ip": first, "other_concept_ip": second, **fields})

    def test_mutual_links_receipts_replay_revision_and_audit(self):
        for ip in "ABC":
            self.concept(ip)
        before = self.state()[0]
        add = self.relation("relate_concepts", "B", "A", request_id="add")
        removed = self.relation("unrelate_concepts", "A", "B", request_id="remove")
        self.assertEqual(add["revision"], before["revision"] + 1)
        self.assertEqual(removed["revision"], before["revision"] + 2)
        meta, usage = self.state()
        self.assertEqual(meta["content_generation"], before["content_generation"] + 2)
        self.assertEqual(usage["A"], usage["B"])
        self.assertGreater(usage["A"], usage["C"])
        after = self.persisted_state()
        self.assertEqual(self.relation("relate_concepts", "B", "A", request_id="add"), add)
        self.assertEqual(self.relation("unrelate_concepts", "A", "B", request_id="remove"), removed)
        self.assertEqual(self.persisted_state(), after)
        self.assertEqual([row["tool"] for row in self.engine.admin_log(2)], ["unrelate_concepts", "relate_concepts"])
        count = TEXTS["belief_count"].format(count=0)
        self.assertEqual(render_tool_result("relate_concepts", add).splitlines(), [
            TEXTS["relate_concepts_receipt"].format(concept_ip="B", other_concept_ip="A"),
            f"concept B — B ({count})", "  related: A (A)", f"concept A — A ({count})", "  related: B (B)",
        ])
        self.assertEqual(render_tool_result("unrelate_concepts", removed).splitlines(), [
            TEXTS["unrelate_concepts_receipt"].format(concept_ip="A", other_concept_ip="B"),
            f"concept A — A ({count})", f"concept B — B ({count})",
        ])

    def test_relation_errors_and_shared_differentiation_links(self):
        self.concept("SOURCE")
        self.create("SOURCE-1")
        self.engine.manage_concept("differentiate", concept_ip="SOURCE", new_concept_ip="NEW", name="New",
                                   understanding="topic", entry_ips=["SOURCE-1"])
        before = self.persisted_state()
        self.assert_error("CONCEPTS_ALREADY_RELATED", self.relation, "relate_concepts", "NEW", "SOURCE")
        for tool in ("relate_concepts", "unrelate_concepts"):
            self.assert_error("SAME_CONCEPT", self.relation, tool, "SOURCE", "SOURCE")
            for pair in (("SOURCE", "NEX"), ("NEX", "SOURCE")):
                self.assertEqual(self.assert_error("CONCEPT_NOT_FOUND", self.relation, tool, *pair),
                                 {"concept_ip": "NEX", "similar": ["NEW"]})
        self.assertEqual(self.persisted_state(), before)
        self.relation("unrelate_concepts", "NEW", "SOURCE")
        self.assert_error("CONCEPTS_NOT_RELATED", self.relation, "unrelate_concepts", "SOURCE", "NEW")

    def test_nontransitive_manual_links_survive_merge_and_disappear_on_delete(self):
        for ip in "ABCD":
            self.concept(ip)
        self.relation("relate_concepts", "A", "B")
        self.relation("relate_concepts", "B", "C")

        def neighbours(ip):
            return [row["concept_ip"] for row in self.engine.query_concept(ip)["related_concepts"]]

        self.assertEqual(neighbours("A"), ["B"])
        self.assertEqual(neighbours("C"), ["B"])
        self.engine.manage_concept("merge", concept_ip="B", target_concept_ip="D")
        self.assertEqual(neighbours("D"), ["A", "C"])
        self.assertEqual(neighbours("C"), ["D"])
        self.engine.manage_concept("delete", concept_ip="D")
        self.assertEqual(neighbours("A"), [])
        self.assertEqual(neighbours("C"), [])

    def test_similar_prioritizes_longest_prefix_then_near_edits(self):
        for ip in ("TOPICAREA", "TOPAZ", "XOPIC", "XAPIC", "XABIC", "METRIC"):
            self.concept(ip)
        self.assertEqual(self.assert_error("CONCEPT_NOT_FOUND", self.engine.query_concept, "TOPIC"),
                         {"concept_ip": "TOPIC", "similar": ["TOPICAREA", "TOPAZ", "XOPIC"]})
        self.assertEqual(self.assert_error("CONCEPT_NOT_FOUND", self.create, "XMEXRIC-1")["similar"], ["METRIC"])
        self.assertEqual(self.assert_error("CONCEPT_NOT_FOUND", self.engine.query_concept, "XYZRIC"),
                         {"concept_ip": "XYZRIC", "similar": ["METRIC", "XABIC", "XAPIC"]})
        self.assertEqual(self.assert_error("CONCEPT_NOT_FOUND", self.engine.query_concept, "ABCDEFGHIJK"),
                         {"concept_ip": "ABCDEFGHIJK"})


class PartOptionTests(IsolatedTestCase):
    def test_stdio_rejects_below_minimum_before_startup(self):
        result = subprocess.run([MCP, "--workspace", self.workspace, "--part-bytes", "2047"], capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn(REASONS["below_minimum"].format(minimum=2048), result.stderr.decode())
        self.assertFalse((self.workspace / ".coglib").exists())
