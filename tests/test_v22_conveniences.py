"""Batch and single writes share storage effects, validation and receipt text."""

import json
import subprocess
from unittest.mock import patch

from coglib import contract, store
from coglib.engine import LibraryEngine
from coglib.render import render_tool_result
from tests import CONTRACT, ENTRY, MCP, EngineTestCase, IsolatedTestCase, db_rows

TEXTS = CONTRACT["render_texts"]
REASONS = CONTRACT["error_contract"]["invalid_argument_reasons"]


def create_op(entry_ip, **fields):
    return {"tool": "create_entry", "entry_ip": entry_ip, **(ENTRY | fields)}


class BatchTests(EngineTestCase):
    def batch(self, operations, **fields):
        return self.engine.mutate("write_entries", {"operations": operations, **fields})

    def test_batch_matches_single_writes_in_order_with_one_final_review_alert(self):
        for ip in ("SOURCE", "OTHER", "LAST"):
            self.concept(ip)
        self.create("SOURCE-1")
        self.create("OTHER-1", explanation="@SOURCE-1")
        baseline = store.backup_sqlite_db(self.path, self.temp / "single-writes.db")
        singles = LibraryEngine(baseline, self.engine.library_id)
        operations = [
            create_op("SOURCE-2"),
            {"tool": "update_entry", "entry_ip": "SOURCE-1", "confidence": "high"},
            create_op("LAST-1", belief="@SOURCE-2"),
        ]
        receipts = []
        for op in operations:
            args = op.copy()
            tool = args.pop("tool")
            receipts.append(singles.mutate(tool, args))
        batch = self.batch(operations, request_id="once")
        for sql in ("SELECT family_ip, last_used_seq FROM families ORDER BY family_ip",
                    "SELECT key, value FROM meta ORDER BY key",
                    "SELECT page, entry_ip FROM diary_page_changes ORDER BY entry_ip",
                    "SELECT tool, action, actor, summary_json FROM audit_log ORDER BY seq"):
            self.assertEqual(db_rows(self.path, sql), db_rows(baseline, sql))
        self.assertEqual(self.engine.admin_inspect(), singles.admin_inspect())
        self.assertEqual(self.engine.admin_entry("LAST-1"), singles.admin_entry("LAST-1"))
        self.assertEqual(len(batch["pending_reviews_reminder"]), 1)
        self.assertEqual(batch["pending_reviews_reminder"][0]["level"], "grey")
        expected = [TEXTS["write_entries_summary"].format(written=3, refused=0, skipped=0)]
        for n, (op, receipt) in enumerate(zip(operations, receipts), 1):
            first = render_tool_result(op["tool"], receipt).splitlines()[0]
            expected.append(f"#{n} {first}")
        expected.extend(f"concept {ip} — {ip} ({label})" for ip, label in (
            ("SOURCE", TEXTS["belief_count"].format(count=2)), ("LAST", TEXTS["belief_count_one"]),
        ))
        # The standalone upstream update shows the review raised outside its own concept.
        alert = render_tool_result("update_entry", receipts[1]).split("\n\n")[-1]
        self.assertEqual(render_tool_result("write_entries", batch), "\n".join(expected) + "\n\n" + alert)
        self.engine.mutate("ack_review", {"entry_ip": "OTHER-1"})
        before = self.persisted_state()
        self.assertEqual(self.batch(operations, request_id="once"), batch)
        self.assert_error("IDEMPOTENCY_CONFLICT", self.batch, operations[::-1], request_id="once")
        self.assertEqual(self.persisted_state(), before)

    def test_refusal_keeps_prefix_and_skips_suffix_even_on_replay(self):
        self.concept("A")
        operations = [create_op(ip) for ip in ("A-1", "A-1", "A-2", "A-3")]
        batch = self.batch(operations, request_id="prefix")
        details = self.assert_error("ADDRESS_OCCUPIED", self.create, "A-1")
        error = {"code": "ADDRESS_OCCUPIED", "message": CONTRACT["error_contract"]["codes"]["ADDRESS_OCCUPIED"],
                 "details": details}
        first = render_tool_result("create_entry", {"entry_ip": "A-1", "revision": 2}).splitlines()[0]
        refusal, *detail_lines = render_tool_result("create_entry", error, is_error=True).splitlines()
        self.assertEqual(render_tool_result("write_entries", batch).splitlines(), [
            TEXTS["write_entries_summary"].format(written=1, refused=1, skipped=2),
            "#1 " + first, "#2 " + refusal, *("  " + line for line in detail_lines),
            TEXTS["write_entries_stopped"].format(number=2, skipped="#3, #4"),
            f"concept A — A ({TEXTS['belief_count_one']})",
        ])
        self.assertEqual(db_rows(self.path, "SELECT entry_ip FROM diary_page_changes"), [("A-1",)])
        self.assertEqual(db_rows(self.path, "SELECT entry_number FROM entries"), [(1,)])
        self.engine.write_entry("delete", "A-1")
        self.assertEqual(self.batch(operations, request_id="prefix"), batch)
        self.assertEqual(db_rows(self.path, "SELECT entry_number FROM entries"), [])

    def test_one_transaction_isolates_earlier_writes_and_undoes_a_late_refusal(self):
        self.concept("A")
        apply = self.engine._apply_write
        attempts = []

        def observe(db, tool, args, actor):
            receipt = apply(db, tool, args, actor)
            attempts.append(args["entry_ip"])
            self.assertEqual(db_rows(self.path, "SELECT entry_number FROM entries"), [])
            if args["entry_ip"] == "A-2":
                raise contract.error("STORAGE_ERROR")
            return receipt

        with patch.object(self.engine, "_apply_write", observe):
            batch = self.batch([create_op(ip) for ip in ("A-1", "A-2", "A-3")])
        self.assertEqual(attempts, ["A-1", "A-2"])
        self.assertEqual(batch["outcomes"][1]["error"]["code"], "STORAGE_ERROR")
        self.assertEqual(db_rows(self.path, "SELECT entry_number FROM entries"), [(1,)])
        self.assertEqual(db_rows(self.path, "SELECT entry_ip FROM diary_page_changes"), [("A-1",)])
        self.assertEqual(self.state()[0]["revision"], 2)
        self.assertEqual(len(self.engine.admin_log()), 2)

    def test_schema_rejects_whole_call_then_single_tool_validation_stops_in_order(self):
        self.concept("A")
        good = create_op("A-1")
        before = self.persisted_state()
        for ops in ([], [good] * 11, [good, good | {"request_id": "inner"}],
                    [good, good | {"confidence": "unknown"}], [good, good | {"tool": "delete_entry"}]):
            self.assert_error("INVALID_ARGUMENT", self.batch, ops)
        missing_ip = self.assert_error("INVALID_ARGUMENT", self.batch, [good, {"tool": "create_entry"}])
        self.assertEqual(missing_ip["field"], "arguments.operations[1]")
        self.assertEqual(self.persisted_state(), before)
        bad_args = {"entry_ip": "A-2", "belief": "incomplete"}
        reason = REASONS["missing_with_example"].format(fields="confidence, explanation, evidence_chain",
                    example=json.dumps(CONTRACT["epistemic_example"]["arguments"], ensure_ascii=False))
        self.assertEqual(self.assert_error("INVALID_ARGUMENT", self.engine.mutate, "create_entry", bad_args),
                         {"field": "arguments", "reason": reason})
        receipt = self.batch([good, {"tool": "create_entry", **bad_args}])
        self.assertEqual(receipt["outcomes"][1]["error"]["details"], {"field": "arguments", "reason": reason})
        self.assertIn(TEXTS["write_entries_stopped"].format(number=2, skipped=""),
                      render_tool_result("write_entries", receipt).splitlines())
        empty_update = self.batch([{"tool": "update_entry", "entry_ip": "A-1"}])
        self.assertEqual(empty_update["outcomes"][0]["error"]["details"]["reason"], REASONS["update_entry_empty"])
        self.assertEqual(self.assert_error("INVALID_ARGUMENT", self.engine.mutate, "update_entry", {})["reason"],
                         REASONS["missing"].format(fields="entry_ip"))

    def test_still_one_thing_uses_final_count_for_each_receiving_concept(self):
        for ip in "ABC":
            self.concept(ip)
            for number in range(1, 9):
                self.create(f"{ip}-{number}")
        result = self.batch([create_op("A-9"), create_op("A-10"), create_op("B-9"),
                             {"tool": "update_entry", "entry_ip": "C-1", "belief": "revised"}])
        lines = render_tool_result("write_entries", result).splitlines()
        for ip, count in (("A", 10), ("B", 9)):
            self.assertEqual(lines.count(TEXTS["still_one_thing"].format(concept_ip=ip, count=count)), 1)
        for ip, count in (("A", 9), ("C", 8)):
            self.assertNotIn(TEXTS["still_one_thing"].format(concept_ip=ip, count=count), lines)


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
