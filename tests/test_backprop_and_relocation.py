"""Acceptance §VIII.5–7: object references, relocation preflight, and retries."""

from coglib import render, store
from coglib.contract import RENDER_TEXTS
from tests import CONTRACT, ENTRY, EngineTestCase, db_rows


def affected(entry_ip, target_ip, field, occurrences, review_level):
    return dict(entry_ip=entry_ip, target_ip=target_ip, field=field, occurrences=occurrences,
                review_level=review_level)


def review(entry_ip, target_ip, fields, level="grey"):
    return dict(entry_ip=entry_ip, target_ip=target_ip, fields=fields, level=level,
                event={"grey": "updated", "black": "deleted"}[level])


def review_context(upstream_belief, upstream_confidence, *, downstream_belief=ENTRY["belief"], citations=()):
    return dict(upstream_belief=upstream_belief, upstream_confidence=upstream_confidence,
                downstream_belief=downstream_belief, downstream_confidence=ENTRY["confidence"],
                citations=[{"field": field, "excerpt": excerpt} for field, excerpt in citations])


class BackpropagationTests(EngineTestCase):
    def test_only_belief_or_confidence_updates_notify_downstream_and_content_changes_clear_own_grey(self):
        for ip in ("UP", "SRC", "DOWN"):
            self.concept(ip)
        self.create("UP-1")
        self.create("SRC-1", explanation="@UP-1")
        self.create("DOWN-1", evidence_chain="@SRC-1")

        self.engine.write_entry("update", "UP-1", confidence="low")
        explanation = self.engine.write_entry("update", "SRC-1", explanation="changed explanation")
        self.assertEqual(explanation["affected_references"], [])
        self.assertEqual(self.engine.query_entry("SRC-1")["pending_reviews"], [])
        self.assertEqual(self.engine.query_entry("DOWN-1")["pending_reviews"], [])

        self.engine.write_entry("update", "UP-1", confidence="medium")
        evidence = self.engine.write_entry("update", "SRC-1", evidence_chain="changed evidence")
        self.assertEqual(evidence["affected_references"], [])
        self.assertEqual(self.engine.query_entry("SRC-1")["pending_reviews"], [])
        self.assertEqual(self.engine.query_entry("DOWN-1")["pending_reviews"], [])

        belief = self.engine.write_entry("update", "SRC-1", belief="changed belief")
        self.assertEqual(belief["affected_references"], [
            affected("DOWN-1", "SRC-1", "evidence_chain", 1, "grey_updated")
        ])
        self.engine.write_entry("ack_review", "DOWN-1", reason="The new wording supports the evidence.")
        confidence = self.engine.write_entry("update", "SRC-1", confidence="high")
        self.assertEqual(confidence["affected_references"], [
            affected("DOWN-1", "SRC-1", "evidence_chain", 1, "grey_updated")
        ])

    def test_only_submitted_prose_is_validated_in_create_and_update(self):
        self.concept("A", "literal @MISSING-5 and @A-1")
        self.create("A-1")
        before = self.persisted_state()
        for field in ("belief", "explanation", "evidence_chain"):
            for action, entry_ip, operation in (
                ("create", "A-2", self.create),
                ("update", "A-1", lambda ip, **fields: self.engine.write_entry("update", ip, **fields)),
            ):
                with self.subTest(field=field, action=action):
                    for target in ("ABSENT-8", "A-1000000000"):
                        self.assertEqual(
                            self.assert_error("REFERENCE_NOT_FOUND", operation, entry_ip, **{field: "见@" + target}),
                            {"target_ip": target, "field": field},
                        )
                    self.assertEqual(
                        self.assert_error("SELF_REFERENCE", operation, entry_ip, **{field: f"(@{entry_ip})"}),
                        {"entry_ip": entry_ip, "target_ip": entry_ip, "field": field},
                    )
        self.assertEqual(self.persisted_state(), before)
        receipt = self.create("A-2", belief="(@A-1) user@MISSING-5 @A-10x",
                              explanation="见@A-1和@A-1。", evidence_chain="@A-1")
        self.assertEqual(receipt["references"], [
            {"target_ip": "A-1", "field": field, "occurrences": count, "status": "live"}
            for field, count in (("belief", 1), ("evidence_chain", 1), ("explanation", 2))
        ])
        self.engine.manage_concept("update", concept_ip="A", name="A", understanding="@GHOST-7")
        upstream = self.engine.admin_entry("A-1")
        self.assertEqual(upstream["outbound_references"], [])
        self.assertEqual(len(upstream["inbound_references"]), 3)
        self.assertEqual(upstream["concept_ip"], "A")
        self.assertEqual(self.engine.query_concept("A")["understanding"], "@GHOST-7")

    def test_one_hop_full_grey_dedup_upgrade_and_live_addresses(self):
        for ip in ("METHOD", "MODEL", "RESULT", "LATER", "MOVED", "NEWMETHOD"):
            self.concept(ip)
        self.create("METHOD-1")
        self.create("MODEL-2", belief="@METHOD-1", evidence_chain="@METHOD-1 and @METHOD-1")
        self.create("RESULT-3", explanation="@METHOD-1")
        self.create("LATER-1", explanation="@MODEL-2")
        example = CONTRACT["reference_notification_example"]

        def original_context(belief):
            model, result = example["pending_reviews_reminder"]
            return [model | review_context(belief, "medium", downstream_belief="@METHOD-1",
                                           citations=[("evidence_chain", "@METHOD-1 and @METHOD-1")]),
                    result | review_context(belief, "medium", citations=[("explanation", "@METHOD-1")])]

        first = self.engine.write_entry("update", "METHOD-1", belief="first revision")
        self.assertEqual(first, example | {"revision": first["revision"], "field_lengths": first["field_lengths"],
                                          "pending_reviews_reminder": original_context("first revision"),
                                          "references": [], "concepts": [
                                              {"concept_ip": "METHOD", "name": "METHOD", "entry_count": 1,
                                               "related_concepts": []}]})
        self.assertEqual(self.engine.query_entry("LATER-1")["pending_reviews"], [])
        repeated = self.engine.write_entry("update", "METHOD-1", belief="second revision")
        self.assertEqual(repeated["affected_references"], example["affected_references"])
        self.assertEqual(repeated["pending_reviews_reminder"], original_context("second revision"))

        self.engine.manage_concept("move_entry", entry_ip="MODEL-2", target_concept_ip="MOVED", target_entry_number=8)
        self.engine.manage_concept("move_entry", entry_ip="METHOD-1", target_concept_ip="NEWMETHOD")
        expected = [review("MOVED-8", "NEWMETHOD-1", ["belief", "evidence_chain"]),
                    review("RESULT-3", "NEWMETHOD-1", ["explanation"])]
        self.assertEqual(self.engine.view_index()["pending_reviews"], expected)
        self.assertEqual(self.engine.query_concept("MOVED")["pending_reviews"], expected[:1])
        self.assertEqual(self.engine.query_entry("MOVED-8")["pending_reviews"], expected[:1])
        replacement = self.create("METHOD-1", belief="new object at old address")
        self.assertEqual(replacement["pending_reviews_reminder"], expected)
        self.assertEqual(self.engine.admin_entry("METHOD-1")["inbound_references"], [])
        self.assertEqual(self.engine.admin_entry("LATER-1")["explanation"], "@MOVED-8")
        repropagated = self.engine.write_entry("update", "NEWMETHOD-1", confidence="high")
        expected_affected = [affected("MOVED-8", "NEWMETHOD-1", "belief", 1, "grey_updated"),
                             affected("MOVED-8", "NEWMETHOD-1", "evidence_chain", 2, "grey_updated"),
                             affected("RESULT-3", "NEWMETHOD-1", "explanation", 1, "grey_updated")]
        self.assertEqual(repropagated["affected_references"], expected_affected)
        removed = self.engine.write_entry("delete", "NEWMETHOD-1")
        self.assertEqual(removed["affected_references"],
                         [row | {"review_level": "black_deleted"} for row in expected_affected])
        self.assertEqual(removed["pending_reviews_reminder"],
                         [expected[0] | {"event": "deleted", "level": "black"} | review_context(
                             None, None, downstream_belief="@NEWMETHOD-1",
                             citations=[("evidence_chain", "@NEWMETHOD-1 and @NEWMETHOD-1")],
                         ), expected[1] | {"event": "deleted", "level": "black"} | review_context(
                             None, None, citations=[("explanation", "@NEWMETHOD-1")],
                         )])

    def test_noop_clears_zero_greys_and_partial_update_retains_black_until_prose_is_clean(self):
        for ip in ("A", "B", "C", "D"):
            self.concept(ip)
        self.create("A-1")
        self.create("B-1")
        self.create("C-1", belief="original belief", explanation="@A-1 @B-1", evidence_chain="(@B-1)")
        self.create("D-1", explanation="@C-1")
        self.engine.write_entry("update", "A-1", confidence="high")
        self.engine.write_entry("delete", "B-1")
        grey = review("C-1", "A-1", ["explanation"])
        black = review("C-1", "B-1", ["evidence_chain", "explanation"], "black")
        before = self.persisted_state()
        noop = self.engine.write_entry("update", "C-1", belief="original belief")
        self.assertEqual(noop["affected_references"], [])
        self.assertEqual(noop["pending_reviews_reminder"], [grey, black])
        self.assertNotIn("retained_fields", noop)
        self.assertNotIn("retained_fields_notice", noop)
        self.assertEqual(self.persisted_state(), before)

        changed = self.engine.write_entry("update", "C-1", belief="amended")
        downstream = review("D-1", "C-1", ["explanation"])
        self.assertEqual(changed["retained_fields"], ["explanation", "evidence_chain"])
        self.assertEqual(changed["retained_fields_notice"], CONTRACT["reference_notification_example"]["retained_fields_notice"])
        self.assertEqual(changed["affected_references"], [affected("D-1", "C-1", "explanation", 1, "grey_updated")])
        self.assertEqual(changed["pending_reviews_reminder"], [black, downstream | review_context(
            "amended", "medium", citations=[("explanation", "@C-1")],
        )])
        current = self.engine.admin_entry("C-1")
        self.assertEqual(current["explanation"], "@A-1 @B-1")
        self.assertEqual(current["evidence_chain"], "(@B-1)")
        self.assert_error("REFERENCE_NOT_FOUND", self.engine.write_entry, "update", "C-1", evidence_chain="(@B-1)")
        self.assert_error("REFERENCE_NOT_FOUND", self.create, "D-2", explanation="@B-1")
        self.assert_error("BLACK_IP_LOCKED", self.create, "B-1")
        partial = self.engine.write_entry("update", "C-1", explanation="still @A-1")
        self.assertEqual(partial["pending_reviews_reminder"],
                         [review("C-1", "B-1", ["evidence_chain"], "black"), downstream])
        self.assert_error("BLACK_IP_LOCKED", self.create, "B-1")
        self.engine.write_entry("update", "C-1", evidence_chain="replacement evidence")
        self.create("B-1")
        self.assertEqual(self.engine.view_index()["pending_reviews"], [downstream])

    def test_ack_scoped_and_unscoped_in_mixed_reviews_is_silent_to_content_and_dependents(self):
        for ip in ("A", "B", "C", "D", "E"):
            self.concept(ip)
        for ip in ("A", "B", "C"):
            self.create(f"{ip}-1")
        self.create("D-1", explanation="@A-1 @B-1 @C-1")
        self.create("E-1", explanation="@D-1")
        for ip in ("A", "B"):
            self.engine.write_entry("update", f"{ip}-1", confidence="low")
        self.engine.write_entry("delete", "C-1")
        state = self.state()
        before = self.engine.admin_entry("D-1")
        reason = "The evidence still supports the claim."
        self.assertEqual(self.assert_error("CANNOT_ACK_BLACK_LINK", self.engine.write_entry, "ack_review", "D-1",
                                           target_ip="C-1", reason=reason), {"entry_ip": "D-1", "target_ip": "C-1"})
        scoped = self.engine.write_entry("ack_review", "D-1", target_ip="A-1", reason=reason)
        black = review("D-1", "C-1", ["explanation"], "black")
        self.assertEqual(scoped, {"entry_ip": "D-1", "status": "ack_review", "revision": state[0]["revision"],
                                  "reason": reason,
                                  "pending_reviews_reminder": [review("D-1", "B-1", ["explanation"]), black]})
        self.assert_error("REVIEW_NOT_FOUND", self.engine.write_entry, "ack_review", "D-1", target_ip="A-1", reason=reason)
        unscoped = self.engine.write_entry("ack_review", "D-1", reason=reason)
        self.assertEqual(unscoped["pending_reviews_reminder"], [black])
        self.assert_error("REVIEW_NOT_FOUND", self.engine.write_entry, "ack_review", "D-1", reason=reason)
        self.assertEqual(self.state(), state)
        self.assertEqual(self.engine.admin_entry("D-1"), before | {"pending_reviews": [black]})
        self.assertEqual(self.engine.admin_entry("E-1")["pending_reviews"], [])

    def test_cascade_reports_co_deleted_references_without_locking_them(self):
        self.concept("NEW")
        self.concept("DOWN")
        self.create("NEW-1")
        self.create("NEW-8", belief="@NEW-1")
        self.create("DOWN-1", evidence_chain="@NEW-8")
        before = self.persisted_state()
        self.assert_error("CONCEPT_NOT_EMPTY", self.engine.manage_concept, "delete", concept_ip="NEW")
        self.assertEqual(self.persisted_state(), before)
        result = self.engine.manage_concept("delete", concept_ip="NEW", cascade=True)
        self.assertEqual(result["affected_references"], [
            affected("DOWN-1", "NEW-8", "evidence_chain", 1, "black_deleted"),
            affected("NEW-8", "NEW-1", "belief", 1, None),
        ])
        self.assertEqual(result["pending_reviews_reminder"], [review("DOWN-1", "NEW-8", ["evidence_chain"], "black")
                         | review_context(None, None, citations=[("evidence_chain", "@NEW-8")])])
        rendered = render.render_tool_result("delete_concept", result)
        self.assertIn(RENDER_TEXTS["review_black_group_heading"].format(target="NEW-8"), rendered)
        self.assertIn(RENDER_TEXTS["review_black_guidance"], rendered)
        self.assertEqual(self.assert_error("BLACK_IP_LOCKED", self.concept, "NEW"),
                         {"concept_ip": "NEW", "locked_ips": ["NEW-8"]})
        self.engine.write_entry("delete", "DOWN-1")
        self.concept("NEW")
        self.create("NEW-8")
        self.create("NEW-1")
        self.assertEqual(self.engine.view_index()["pending_reviews"], [])

    def test_multiple_downstreams_hold_lock_until_last_downstream_is_deleted(self):
        for ip in ("A", "B", "C"):
            self.concept(ip)
        self.create("A-1")
        self.create("B-1", belief="@A-1")
        self.create("C-1", explanation="@A-1")
        self.engine.write_entry("delete", "A-1")
        self.engine.write_entry("delete", "B-1")
        self.assert_error("BLACK_IP_LOCKED", self.create, "A-1")
        result = self.engine.write_entry("delete", "C-1")
        self.assertNotIn("pending_reviews_reminder", result)
        self.create("A-1")

    def test_review_context_uses_current_beliefs_and_exact_bounded_citations(self):
        self.concept("MEDIA")
        self.concept("CRYPTO")
        self.create("MEDIA-2")
        self.create("MEDIA-3", belief="The coverage depends on @MEDIA-2.", confidence="high",
                    evidence_chain="Sources recorded by @MEDIA-2.")
        self.create("CRYPTO-1")
        self.create("CRYPTO-10")
        first = "对照 @CRYPTO-1 和 @CRYPTO-1。"
        long_line = "甲" * 100 + "(@CRYPTO-1)" + "乙" * 100
        self.create("CRYPTO-3", belief="The security estimate still depends on the premise.", confidence="low",
                    explanation=f"Other premise @CRYPTO-10.\n{first}\n{long_line}\nThird @CRYPTO-1.")

        expected = []
        for target, entry, upstream, downstream, confidence, citations in (
            ("MEDIA-2", "MEDIA-3", "Coverage now excludes syndicated stories.", "The coverage depends on @MEDIA-2.",
             "high", [("evidence_chain", "Sources recorded by @MEDIA-2.")]),
            ("CRYPTO-1", "CRYPTO-3", "The estimate assumes independent keys.",
             "The security estimate still depends on the premise.", "low",
             [("explanation", f"…{first}…"), ("explanation", "…" + "甲" * 79 + "(@CRYPTO-1)" + "乙" * 79 + "…")]),
        ):
            receipt = self.engine.write_entry("update", target, belief=upstream, confidence="high")
            detail = next(item for item in receipt["pending_reviews_reminder"] if item["target_ip"] == target)
            self.assertEqual(detail["entry_ip"], entry)
            self.assertEqual({key: detail[key] for key in ("upstream_belief", "upstream_confidence",
                                                          "downstream_belief", "downstream_confidence", "citations")},
                             review_context(upstream, "high", downstream_belief=downstream, citations=citations)
                             | {"downstream_confidence": confidence})
            write_text = render.render_tool_result("update_entry", receipt)
            self.assertIn(upstream, write_text)
            self.assertIn(downstream, write_text)
            self.assertNotIn("@CRYPTO-10", write_text)
            for _, excerpt in citations:
                self.assertIn(excerpt, write_text)
            expected.append(detail)

        listing = self.engine.list_reviews()
        self.assertEqual(listing["pending_reviews"], expected[::-1])
        text = render.render_tool_result("list_reviews", listing)
        for detail in expected:
            self.assertIn(detail["upstream_belief"], text)
            self.assertIn(detail["downstream_belief"], text)
            for citation in detail["citations"]:
                self.assertIn(citation["excerpt"], text)
        self.assertNotIn("@CRYPTO-10", text)
        self.assertEqual(text.count(RENDER_TEXTS["review_grey_guidance"]), 1)

    def test_receipts_expand_five_new_reviews_and_keep_earlier_reviews_compact(self):
        for ip in ("TOPIC", "DOWN", "OLD", "FAR"):
            self.concept(ip)
        self.create("TOPIC-1")
        self.create("OLD-1", belief="Old premise body.")
        self.create("TOPIC-2", belief="Earlier focal belief.", explanation="Prior evidence @OLD-1.")
        self.create("FAR-1", belief="Earlier remote belief.", explanation="Remote evidence @OLD-1.")
        self.engine.write_entry("delete", "OLD-1")
        numbers = (7, 3, 2, 10, 4, 5, 6)
        for number in numbers:
            self.create(f"DOWN-{number}", belief=f"Dependent belief {number}.", explanation=f"Support {number} @TOPIC-1.")

        receipt = self.engine.write_entry("update", "TOPIC-1", belief="Revised premise body.")
        reviews = receipt["pending_reviews_reminder"]
        expected = [f"DOWN-{number}" for number in (10, 2, 3, 4, 5)]
        self.assertEqual([item["entry_ip"] for item in reviews if "downstream_belief" in item], expected)
        text = render.render_tool_result("update_entry", receipt)
        self.assertIn('<coglib:review_alert black="2" grey="7">', text)
        positions = [text.index(f"- {ip} [medium]") for ip in expected]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("Dependent belief 6.", text)
        self.assertNotIn("Dependent belief 7.", text)
        self.assertIn(RENDER_TEXTS["review_group_more"].format(count=2), text)
        self.assertIn(RENDER_TEXTS["review_black"].format(entries="TOPIC-2", target="OLD-1"), text)
        self.assertIn(RENDER_TEXTS["reviews_elsewhere"].format(count=1), text)
        for hidden in ("Prior evidence", "Remote evidence", "Earlier focal belief", "Earlier remote belief",
                       RENDER_TEXTS["review_black_guidance"]):
            self.assertNotIn(hidden, text)

        listing = self.engine.list_reviews()
        self.assertTrue(all("downstream_belief" in item for item in listing["pending_reviews"]))
        text = render.render_tool_result("list_reviews", listing)
        for number in numbers:
            self.assertIn(f"Dependent belief {number}.", text)
        self.assertIn("Prior evidence", text)
        self.assertIn("Remote evidence", text)
        self.assertNotIn(RENDER_TEXTS["review_group_more"].format(count=2), text)
        self.assertLess(text.index(RENDER_TEXTS["review_black_group_heading"].format(target="OLD-1")),
                        text.index(RENDER_TEXTS["review_grey_group_heading"].format(target="TOPIC-1", confidence="medium")))

        for tool, result in (("view_index", self.engine.view_index(expanded_concepts=[])),
                             ("query_concept", self.engine.query_concept("DOWN"))):
            self.assertTrue(all("downstream_belief" not in item for item in result["pending_reviews"]))
            compact = render.render_tool_result(tool, result).split("<coglib:review_alert", 1)[1].split(
                "</coglib:review_alert>", 1,
            )[0]
            self.assertIn(RENDER_TEXTS["review_grey_multiple"].format(
                entries=", ".join(sorted(f"DOWN-{number}" for number in numbers)), target="TOPIC-1",
            ), compact)
            for hidden in ("Revised premise body.", "Dependent belief", "Support", "Prior evidence"):
                self.assertNotIn(hidden, compact)


class RelocationTests(EngineTestCase):
    def test_invalid_relocations_and_outside_map_keys_leave_everything_unchanged(self):
        for ip in ("A", "B"):
            self.concept(ip)
            self.create(f"{ip}-1")
        self.create("A-2")
        before = self.persisted_state()
        for action, args in (
            ("readdress", {"concept_ip": "A", "new_concept_ip": "A"}),
            ("merge", {"concept_ip": "A", "target_concept_ip": "A"}),
            ("merge", {"concept_ip": "A", "target_concept_ip": "B", "entry_number_map": {"B-1": 4}}),
            ("differentiate", {"concept_ip": "A", "new_concept_ip": "C", "entry_ips": ["A-1"],
                               "entry_number_map": {"A-2": 4}, "name": "C", "understanding": "differentiate"}),
            ("differentiate", {"concept_ip": "A", "new_concept_ip": "C", "entry_ips": ["B-1"],
                               "name": "C", "understanding": "differentiate"}),
        ):
            with self.subTest(action=action, args=args):
                details = self.assert_error("INVALID_RELOCATION", self.engine.manage_concept, action, **args)
                self.assertTrue(details)
                self.assertEqual(self.persisted_state(), before)

    def test_whole_new_concept_black_lock_preflight_includes_unmapped_conflict(self):
        for ip in ("NEW", "SOURCE", "DOWN"):
            self.concept(ip)
        self.create("NEW-9")
        self.create("SOURCE-1")
        self.create("DOWN-1", belief="@NEW-9")
        self.engine.manage_concept("delete", concept_ip="NEW", cascade=True)
        before = self.persisted_state()
        self.assertEqual(self.assert_error("BLACK_IP_LOCKED", self.concept, "NEW"),
                         {"concept_ip": "NEW", "locked_ips": ["NEW-9"]})
        for action, extra in (
            ("readdress", {}), ("differentiate", {"entry_ips": ["SOURCE-1"], "name": "NEW", "understanding": "new split"}),
        ):
            with self.subTest(action=action):
                detail = self.assert_error("RELOCATION_CONFLICT", self.engine.manage_concept, action,
                                           concept_ip="SOURCE", new_concept_ip="NEW", **extra)
                self.assertEqual(detail, {"conflicts": [{"kind": "black_locked", "destination_ip": "NEW-9",
                                                         "source_entry_ips": []}]})
                self.assertEqual(self.persisted_state(), before)
        self.engine.write_entry("update", "DOWN-1", belief="clean")
        self.engine.manage_concept("readdress", concept_ip="SOURCE", new_concept_ip="NEW")
        self.assertEqual(self.engine.admin_entry("NEW-1")["entry_ip"], "NEW-1")

    def test_existing_family_exact_black_lock_and_complete_multi_conflict_report(self):
        for ip in ("SOURCE", "TARGET", "DOWN"):
            self.concept(ip)
        for number in (1, 2, 3, 4):
            self.create(f"SOURCE-{number}")
        self.create("TARGET-1")
        self.create("TARGET-3")
        self.create("DOWN-1", explanation="@TARGET-3")
        self.engine.write_entry("delete", "TARGET-3")
        before = self.persisted_state()
        conflict = self.assert_error(
            "RELOCATION_CONFLICT", self.engine.manage_concept, "merge", concept_ip="SOURCE",
            target_concept_ip="TARGET", entry_number_map={"SOURCE-2": 1},
        )
        self.assertEqual(conflict, {"conflicts": [
            {"kind": "batch_duplicate", "destination_ip": "TARGET-1", "source_entry_ips": ["SOURCE-1", "SOURCE-2"]},
            {"kind": "occupied", "destination_ip": "TARGET-1", "source_entry_ips": ["SOURCE-1", "SOURCE-2"]},
            {"kind": "black_locked", "destination_ip": "TARGET-3", "source_entry_ips": ["SOURCE-3"]},
        ]})
        self.assertEqual(
            self.assert_error("RELOCATION_CONFLICT", self.engine.manage_concept, "move_entry",
                              entry_ip="SOURCE-3", target_concept_ip="TARGET"),
            {"conflicts": [{"kind": "black_locked", "destination_ip": "TARGET-3", "source_entry_ips": ["SOURCE-3"]}]},
        )
        self.assertEqual(self.persisted_state(), before)
        moved = self.engine.manage_concept("move_entry", entry_ip="SOURCE-3", target_concept_ip="TARGET",
                                          target_entry_number=999999999)
        self.assertEqual(moved["address_mappings"], [{"from": "SOURCE-3", "to": "TARGET-999999999"}])
        merged = self.engine.manage_concept("merge", concept_ip="SOURCE", target_concept_ip="TARGET",
                                           entry_number_map={"SOURCE-1": 5})
        self.assertEqual(merged["address_mappings"], [
            {"from": "SOURCE-1", "to": "TARGET-5"}, {"from": "SOURCE-2", "to": "TARGET-2"},
            {"from": "SOURCE-4", "to": "TARGET-4"},
        ])
        self.assertEqual(merged["pending_reviews_reminder"], [review("DOWN-1", "TARGET-3", ["explanation"], "black")])
        self.assert_error("CONCEPT_NOT_FOUND", self.engine.query_concept, "SOURCE")

    def test_move_and_merge_enforce_destination_capacity_and_roll_back(self):
        self.concept("A")
        self.concept("B")
        self.create("A-11")
        for n in range(1, 11):
            self.create(f"B-{n}")
        before = self.persisted_state()
        details = {"concept_ip": "B"}
        self.assertEqual(self.assert_error("CONCEPT_FULL", self.engine.manage_concept, "move_entry",
                                           entry_ip="A-11", target_concept_ip="B"), details)
        self.assertEqual(self.assert_error("CONCEPT_FULL", self.engine.manage_concept, "merge",
                                           concept_ip="A", target_concept_ip="B"), details)
        self.assertEqual(self.persisted_state(), before)

        self.engine.write_entry("delete", "B-10")
        self.create("A-12")
        before = self.persisted_state()
        self.assertEqual(self.assert_error("CONCEPT_FULL", self.engine.manage_concept, "merge",
                                           concept_ip="A", target_concept_ip="B"), {"concept_ip": "B"})
        self.assertEqual(self.persisted_state(), before)

    def test_rewrites_original_spans_keep_dead_links_and_are_silent_for_other_entries(self):
        for ip in ("FRUIT", "VALIDATION", "SUMMARY", "FOLLOWUP", "OLD"):
            self.concept(ip)
        self.create("FRUIT-1")
        self.create("FRUIT-10")
        self.create("OLD-1")
        self.create("SUMMARY-2", explanation="见@FRUIT-1和(@FRUIT-10)，@FRUIT-10x user@FRUIT-1 @OLD-1")
        self.create("FOLLOWUP-1", belief="@SUMMARY-2")
        self.engine.write_entry("delete", "OLD-1")
        self.engine.manage_concept("update", concept_ip="SUMMARY", name="SUMMARY", understanding="literal @FRUIT-1")
        before, mru = self.state()
        before_audit = self.engine.admin_log()
        downstream = db_rows(self.path, "SELECT object_id FROM entries WHERE explanation LIKE '见%'")
        pending = self.engine.view_index()["pending_reviews"]
        result = self.engine.manage_concept("move_entry", entry_ip="FRUIT-1", target_concept_ip="VALIDATION",
                                           target_entry_number=3)
        expected = CONTRACT["auto_rewrite_notice_example"] | {
            "entry_ip": "FRUIT-1",
            "revision": before["revision"] + 1, "pending_reviews_reminder": pending,
            "concepts": [{"concept_ip": "VALIDATION", "name": "VALIDATION", "entry_count": 1,
                          "related_concepts": []}],
        }
        self.assertEqual(result, expected)
        new_state, new_mru = self.state()
        self.assertEqual(new_state["content_generation"], before["content_generation"] + 1)
        self.assertEqual(new_mru, mru | dict.fromkeys(("FRUIT", "VALIDATION"), new_state["last_used_seq"]))
        self.assertEqual(self.engine.admin_log()[1:], before_audit)
        self.assertEqual(self.engine.admin_log()[0]["summary"]["revision"], before["revision"] + 1)
        self.assertEqual(db_rows(self.path, "SELECT object_id FROM entries WHERE explanation LIKE '见%'"), downstream)
        self.assertEqual(self.engine.view_index()["pending_reviews"], pending)
        self.assertEqual(self.engine.admin_entry("SUMMARY-2")["explanation"],
                         "见@VALIDATION-3和(@FRUIT-10)，@FRUIT-10x user@FRUIT-1 @OLD-1")
        self.assertEqual(self.engine.query_concept("SUMMARY")["understanding"], "literal @FRUIT-1")
        self.assertEqual(self.engine.admin_entry("FOLLOWUP-1")["pending_reviews"], [])
        self.assertEqual(self.engine.admin_entry("VALIDATION-3")["inbound_references"], [
            {"entry_ip": "SUMMARY-2", "target_ip": "VALIDATION-3", "field": "explanation",
             "occurrences": 1, "status": "live"},
        ])

    def test_split_rewrites_internal_links_but_emits_notice_only_for_other_entries(self):
        self.concept("A")
        self.create("A-1")
        self.create("A-10", explanation="(@A-1) and @A-10x")
        ids = db_rows(self.path, "SELECT object_id FROM entries ORDER BY entry_number")
        result = self.engine.manage_concept(
            "differentiate", concept_ip="A", new_concept_ip="B", name="B", understanding="new", entry_ips=["A-10", "A-1"],
            entry_number_map={"A-1": 2, "A-10": 3},
        )
        self.assertEqual(result["address_mappings"], [{"from": "A-1", "to": "B-2"}, {"from": "A-10", "to": "B-3"}])
        self.assertNotIn("auto_rewritten_references", result)
        self.assertNotIn("auto_rewrite_notice", result)
        self.assertEqual(self.engine.admin_entry("B-3")["explanation"], "(@B-2) and @A-10x")
        self.assertEqual(self.engine.query_concept("A"),
                         {"concept_ip": "A", "name": "A", "understanding": "topic A", "entry_count": 0,
                          "related_concepts": [{"concept_ip": "B", "name": "B"}], "entries": [], "pending_reviews": []})
        self.assertEqual(db_rows(self.path, "SELECT object_id FROM entries ORDER BY entry_number"), ids)
        self.assertEqual(self.engine.view_index()["pending_reviews"], [])

    def test_rewrite_limits_collect_unicode_violations_and_reject_entire_batch_atomically(self):
        for ip in ("A", "D"):
            self.concept(ip)
        self.create("A-1")
        limits = {"belief": 1000, "evidence_chain": 4000, "explanation": 6000}
        tail = " @A-1"
        capped = {field: ("界🙂" * limit)[:limit - len(tail)] + tail for field, limit in limits.items()}
        self.create("D-1", **capped)
        before = self.persisted_state()
        details = self.assert_error("REWRITE_EXCEEDS_LIMIT", self.engine.manage_concept, "readdress",
                                    concept_ip="A", new_concept_ip="LONG", request_id="atomic")
        self.assertEqual(details, {"violations": [
            {"entry_ip": "D-1", "field": field, "resulting_length": limit + 3}
            for field, limit in limits.items()
        ]})
        self.assertEqual(self.persisted_state(), before)
        success = self.engine.manage_concept("readdress", concept_ip="A", new_concept_ip="B", request_id="atomic")
        self.assertEqual(len(success["auto_rewritten_references"]), 3)
        deep = self.engine.admin_entry("D-1")
        for field, limit in limits.items():
            self.assertEqual(len(deep[field]), limit)
            self.assertTrue(deep[field].endswith(" @B-1"))


class IdempotencyTests(EngineTestCase):
    def test_receipt_storage_failure_rolls_back_mutation_and_audit(self):
        self.concept("A")
        self.create("A-1")
        request = {"action": "update", "entry_ip": "A-1", "belief": "atomic", "request_id": "retry"}
        with store.transaction(self.path, write=True) as db:
            db.execute("""
                CREATE TRIGGER fail_receipt BEFORE INSERT ON idempotency_records
                BEGIN SELECT RAISE(ABORT, 'simulated receipt failure'); END
            """)
        before = self.persisted_state()
        details = self.assert_error("STORAGE_ERROR", self.engine.write_entry, **request)
        self.assertIn("simulated receipt failure", details["reason"])
        self.assertEqual(self.persisted_state(), before)
        with store.transaction(self.path, write=True) as db:
            db.execute("DROP TRIGGER fail_receipt")
        receipt = self.engine.write_entry(**request)
        committed = self.persisted_state()
        self.assertEqual(self.engine.admin_entry("A-1")["belief"], "atomic")
        self.assertEqual(self.engine.write_entry(**request), receipt)
        self.assertEqual(self.persisted_state(), committed)

    def test_replay_returns_stored_base_and_fresh_reviews_with_zero_side_effects(self):
        self.concept("A")
        self.concept("B")
        self.create("A-1")
        self.create("B-1", explanation="@A-1")
        args = {"action": "update", "entry_ip": "A-1", "belief": "first", "request_id": "once"}
        first = self.engine.write_entry(**args)
        grey = review("B-1", "A-1", ["explanation"])
        self.assertEqual(first["pending_reviews_reminder"], [grey | review_context(
            "first", "medium", citations=[("explanation", "@A-1")],
        )])
        self.assertEqual(self.engine.write_entry(**args)["pending_reviews_reminder"], [grey])
        self.engine.write_entry("delete", "A-1")
        before = self.persisted_state()
        replay = self.engine.write_entry(**dict(reversed(list(args.items()))))
        base = {key: value for key, value in first.items() if key != "pending_reviews_reminder"}
        self.assertEqual(replay, base | {"pending_reviews_reminder": [review("B-1", "A-1", ["explanation"], "black")]})
        self.assertEqual(self.persisted_state(), before)
        self.assertEqual(self.assert_error("IDEMPOTENCY_CONFLICT", self.engine.write_entry, **(args | {"belief": "other"})),
                         {"request_id": "once"})
        self.assert_error("IDEMPOTENCY_CONFLICT", self.engine.manage_concept, "create", concept_ip="C",
                          name="C", understanding="topic", request_id="once")
        self.assertEqual(self.persisted_state(), before)
        self.engine.write_entry("update", "B-1", explanation="clean")
        before = self.persisted_state()
        self.assertEqual(self.engine.write_entry(**args), base)
        self.assertEqual(self.persisted_state(), before)

    def test_nested_object_key_order_is_canonical_but_array_order_is_significant(self):
        self.concept("A")
        self.create("A-1")
        self.create("A-2")
        args = {"action": "differentiate", "concept_ip": "A", "new_concept_ip": "B", "name": "B", "understanding": "new",
                "entry_ips": ["A-1", "A-2"], "entry_number_map": {"A-1": 4, "A-2": 5}, "request_id": "split-once"}
        receipt = self.engine.manage_concept(**args)
        before = self.persisted_state()
        self.assertEqual(self.engine.manage_concept(**(args | {"entry_number_map": {"A-2": 5, "A-1": 4}})), receipt)
        self.assert_error("IDEMPOTENCY_CONFLICT", self.engine.manage_concept, **(args | {"entry_ips": ["A-2", "A-1"]}))
        self.assertEqual(self.persisted_state(), before)
