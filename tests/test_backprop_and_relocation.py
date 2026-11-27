"""Acceptance §VIII.5–7: object references, relocation preflight, and retries."""

from coglib import store
from tests import CONTRACT, EngineTestCase, db_rows


def affected(entry_ip, target_ip, field, occurrences, review_level):
    return dict(entry_ip=entry_ip, target_ip=target_ip, field=field, occurrences=occurrences,
                review_level=review_level)


def review(entry_ip, target_ip, fields, level="grey"):
    return dict(entry_ip=entry_ip, target_ip=target_ip, fields=fields, level=level,
                event={"grey": "updated", "black": "deleted"}[level])


class BackpropagationTests(EngineTestCase):
    def test_only_submitted_prose_is_validated_in_create_and_update(self):
        self.family("A", "literal @MISSING-5 and @A-1")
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
        self.engine.manage_family("update_topic", family_ip="A", topic_description="@GHOST-7")
        upstream = self.engine.admin_entry("A-1")
        self.assertEqual(upstream["outbound_references"], [])
        self.assertEqual(len(upstream["inbound_references"]), 3)
        self.assertEqual(upstream["family_ip"], "A")
        self.assertEqual(self.engine.query_family("A")["topic_description"], "@GHOST-7")

    def test_one_hop_full_grey_dedup_upgrade_and_live_addresses(self):
        for ip in ("METHOD", "MODEL", "RESULT", "LATER", "MOVED", "NEWMETHOD"):
            self.family(ip)
        self.create("METHOD-1")
        self.create("MODEL-2", belief="@METHOD-1", evidence_chain="@METHOD-1 and @METHOD-1")
        self.create("RESULT-3", explanation="@METHOD-1")
        self.create("LATER-1", explanation="@MODEL-2")
        example = CONTRACT["reference_notification_example"]
        first = self.engine.write_entry("update", "METHOD-1", belief="first revision")
        self.assertEqual(first, example | {"revision": first["revision"], "field_lengths": first["field_lengths"],
                                          "references": []})
        self.assertEqual(self.engine.query_entry("LATER-1")["pending_reviews"], [])
        repeated = self.engine.write_entry("update", "METHOD-1", belief="second revision")
        self.assertEqual(repeated["affected_references"], example["affected_references"])
        self.assertEqual(repeated["pending_reviews_reminder"], example["pending_reviews_reminder"])

        self.engine.manage_family("move_entry", entry_ip="MODEL-2", target_family_ip="MOVED", target_entry_number=8)
        self.engine.manage_family("move_entry", entry_ip="METHOD-1", target_family_ip="NEWMETHOD")
        expected = [review("MOVED-8", "NEWMETHOD-1", ["belief", "evidence_chain"]),
                    review("RESULT-3", "NEWMETHOD-1", ["explanation"])]
        self.assertEqual(self.engine.view_index()["pending_reviews"], expected)
        self.assertEqual(self.engine.query_family("MOVED")["pending_reviews"], expected[:1])
        self.assertEqual(self.engine.query_entry("MOVED-8")["pending_reviews"], expected[:1])
        replacement = self.create("METHOD-1", belief="new object at old address")
        self.assertEqual(replacement["pending_reviews_reminder"], expected)
        self.assertEqual(self.engine.admin_entry("METHOD-1")["inbound_references"], [])
        self.assertEqual(self.engine.admin_entry("LATER-1")["explanation"], "@MOVED-8")
        repropagated = self.engine.write_entry("update", "NEWMETHOD-1", confidence="高")
        expected_affected = [affected("MOVED-8", "NEWMETHOD-1", "belief", 1, "grey_updated"),
                             affected("MOVED-8", "NEWMETHOD-1", "evidence_chain", 2, "grey_updated"),
                             affected("RESULT-3", "NEWMETHOD-1", "explanation", 1, "grey_updated")]
        self.assertEqual(repropagated["affected_references"], expected_affected)
        removed = self.engine.write_entry("delete", "NEWMETHOD-1")
        self.assertEqual(removed["affected_references"],
                         [row | {"review_level": "black_deleted"} for row in expected_affected])
        self.assertEqual(removed["pending_reviews_reminder"],
                         [row | {"event": "deleted", "level": "black"} for row in expected])

    def test_noop_clears_zero_greys_and_partial_update_retains_black_until_prose_is_clean(self):
        for ip in ("A", "B", "C", "D"):
            self.family(ip)
        self.create("A-1")
        self.create("B-1")
        self.create("C-1", belief="original belief", explanation="@A-1 @B-1", evidence_chain="(@B-1)")
        self.create("D-1", explanation="@C-1")
        self.engine.write_entry("update", "A-1", confidence="高")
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
        self.assertEqual(changed["pending_reviews_reminder"], [black, downstream])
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
            self.family(ip)
        for ip in ("A", "B", "C"):
            self.create(f"{ip}-1")
        self.create("D-1", explanation="@A-1 @B-1 @C-1")
        self.create("E-1", explanation="@D-1")
        for ip in ("A", "B"):
            self.engine.write_entry("update", f"{ip}-1", confidence="低")
        self.engine.write_entry("delete", "C-1")
        state = self.state()
        before = self.engine.admin_entry("D-1")
        self.assertEqual(self.assert_error("CANNOT_ACK_BLACK_LINK", self.engine.write_entry, "ack_review", "D-1",
                                           target_ip="C-1"), {"entry_ip": "D-1", "target_ip": "C-1"})
        scoped = self.engine.write_entry("ack_review", "D-1", target_ip="A-1")
        black = review("D-1", "C-1", ["explanation"], "black")
        self.assertEqual(scoped, {"entry_ip": "D-1", "status": "ack_review", "revision": state[0]["revision"],
                                  "pending_reviews_reminder": [review("D-1", "B-1", ["explanation"]), black]})
        self.assert_error("REVIEW_NOT_FOUND", self.engine.write_entry, "ack_review", "D-1", target_ip="A-1")
        unscoped = self.engine.write_entry("ack_review", "D-1")
        self.assertEqual(unscoped["pending_reviews_reminder"], [black])
        self.assert_error("REVIEW_NOT_FOUND", self.engine.write_entry, "ack_review", "D-1")
        self.assertEqual(self.state(), state)
        self.assertEqual(self.engine.admin_entry("D-1"), before | {"pending_reviews": [black]})
        self.assertEqual(self.engine.admin_entry("E-1")["pending_reviews"], [])

    def test_cascade_reports_co_deleted_references_without_locking_them(self):
        self.family("NEW")
        self.family("DOWN")
        self.create("NEW-1")
        self.create("NEW-8", belief="@NEW-1")
        self.create("DOWN-1", evidence_chain="@NEW-8")
        before = self.persisted_state()
        self.assert_error("FAMILY_NOT_EMPTY", self.engine.manage_family, "delete", family_ip="NEW")
        self.assertEqual(self.persisted_state(), before)
        result = self.engine.manage_family("delete", family_ip="NEW", cascade=True)
        self.assertEqual(result["affected_references"], [
            affected("DOWN-1", "NEW-8", "evidence_chain", 1, "black_deleted"),
            affected("NEW-8", "NEW-1", "belief", 1, None),
        ])
        self.assertEqual(result["pending_reviews_reminder"], [review("DOWN-1", "NEW-8", ["evidence_chain"], "black")])
        self.assertEqual(self.assert_error("BLACK_IP_LOCKED", self.family, "NEW"),
                         {"family_ip": "NEW", "locked_ips": ["NEW-8"]})
        self.engine.write_entry("delete", "DOWN-1")
        self.family("NEW")
        self.create("NEW-8")
        self.create("NEW-1")
        self.assertEqual(self.engine.view_index()["pending_reviews"], [])

    def test_multiple_downstreams_hold_lock_until_last_downstream_is_deleted(self):
        for ip in ("A", "B", "C"):
            self.family(ip)
        self.create("A-1")
        self.create("B-1", belief="@A-1")
        self.create("C-1", explanation="@A-1")
        self.engine.write_entry("delete", "A-1")
        self.engine.write_entry("delete", "B-1")
        self.assert_error("BLACK_IP_LOCKED", self.create, "A-1")
        result = self.engine.write_entry("delete", "C-1")
        self.assertNotIn("pending_reviews_reminder", result)
        self.create("A-1")


class RelocationTests(EngineTestCase):
    def test_invalid_relocations_and_outside_map_keys_leave_everything_unchanged(self):
        for ip in ("A", "B"):
            self.family(ip)
            self.create(f"{ip}-1")
        self.create("A-2")
        before = self.persisted_state()
        for action, args in (
            ("rename", {"family_ip": "A", "new_family_ip": "A"}),
            ("merge", {"family_ip": "A", "target_family_ip": "A"}),
            ("merge", {"family_ip": "A", "target_family_ip": "B", "entry_number_map": {"B-1": 4}}),
            ("split", {"family_ip": "A", "new_family_ip": "C", "entry_ips": ["A-1"],
                       "entry_number_map": {"A-2": 4}, "topic_description": "split"}),
            ("split", {"family_ip": "A", "new_family_ip": "C", "entry_ips": ["B-1"],
                       "topic_description": "split"}),
        ):
            with self.subTest(action=action, args=args):
                details = self.assert_error("INVALID_RELOCATION", self.engine.manage_family, action, **args)
                self.assertTrue(details)
                self.assertEqual(self.persisted_state(), before)

    def test_whole_new_family_black_lock_preflight_includes_unmapped_conflict(self):
        for ip in ("NEW", "SOURCE", "DOWN"):
            self.family(ip)
        self.create("NEW-9")
        self.create("SOURCE-1")
        self.create("DOWN-1", belief="@NEW-9")
        self.engine.manage_family("delete", family_ip="NEW", cascade=True)
        before = self.persisted_state()
        self.assertEqual(self.assert_error("BLACK_IP_LOCKED", self.family, "NEW"),
                         {"family_ip": "NEW", "locked_ips": ["NEW-9"]})
        for action, extra in (
            ("rename", {}), ("split", {"entry_ips": ["SOURCE-1"], "topic_description": "new split"}),
        ):
            with self.subTest(action=action):
                detail = self.assert_error("RELOCATION_CONFLICT", self.engine.manage_family, action,
                                           family_ip="SOURCE", new_family_ip="NEW", **extra)
                self.assertEqual(detail, {"conflicts": [{"kind": "black_locked", "destination_ip": "NEW-9",
                                                         "source_entry_ips": []}]})
                self.assertEqual(self.persisted_state(), before)
        self.engine.write_entry("update", "DOWN-1", belief="clean")
        self.engine.manage_family("rename", family_ip="SOURCE", new_family_ip="NEW")
        self.assertEqual(self.engine.admin_entry("NEW-1")["entry_ip"], "NEW-1")

    def test_existing_family_exact_black_lock_and_complete_multi_conflict_report(self):
        for ip in ("SOURCE", "TARGET", "DOWN"):
            self.family(ip)
        for number in (1, 2, 3, 4):
            self.create(f"SOURCE-{number}")
        self.create("TARGET-1")
        self.create("TARGET-3")
        self.create("DOWN-1", explanation="@TARGET-3")
        self.engine.write_entry("delete", "TARGET-3")
        before = self.persisted_state()
        conflict = self.assert_error(
            "RELOCATION_CONFLICT", self.engine.manage_family, "merge", family_ip="SOURCE",
            target_family_ip="TARGET", entry_number_map={"SOURCE-2": 1},
        )
        self.assertEqual(conflict, {"conflicts": [
            {"kind": "batch_duplicate", "destination_ip": "TARGET-1", "source_entry_ips": ["SOURCE-1", "SOURCE-2"]},
            {"kind": "occupied", "destination_ip": "TARGET-1", "source_entry_ips": ["SOURCE-1", "SOURCE-2"]},
            {"kind": "black_locked", "destination_ip": "TARGET-3", "source_entry_ips": ["SOURCE-3"]},
        ]})
        self.assertEqual(
            self.assert_error("RELOCATION_CONFLICT", self.engine.manage_family, "move_entry",
                              entry_ip="SOURCE-3", target_family_ip="TARGET"),
            {"conflicts": [{"kind": "black_locked", "destination_ip": "TARGET-3", "source_entry_ips": ["SOURCE-3"]}]},
        )
        self.assertEqual(self.persisted_state(), before)
        moved = self.engine.manage_family("move_entry", entry_ip="SOURCE-3", target_family_ip="TARGET",
                                          target_entry_number=999999999)
        self.assertEqual(moved["address_mappings"], [{"from": "SOURCE-3", "to": "TARGET-999999999"}])
        merged = self.engine.manage_family("merge", family_ip="SOURCE", target_family_ip="TARGET",
                                           entry_number_map={"SOURCE-1": 5})
        self.assertEqual(merged["address_mappings"], [
            {"from": "SOURCE-1", "to": "TARGET-5"}, {"from": "SOURCE-2", "to": "TARGET-2"},
            {"from": "SOURCE-4", "to": "TARGET-4"},
        ])
        self.assertEqual(merged["pending_reviews_reminder"], [review("DOWN-1", "TARGET-3", ["explanation"], "black")])
        self.assert_error("FAMILY_NOT_FOUND", self.engine.query_family, "SOURCE")

    def test_move_and_merge_enforce_destination_capacity_and_roll_back(self):
        self.family("A")
        self.family("B")
        self.create("A-11")
        for n in range(1, 11):
            self.create(f"B-{n}")
        before = self.persisted_state()
        self.assert_error("FAMILY_FULL", self.engine.manage_family, "move_entry",
                          entry_ip="A-11", target_family_ip="B")
        self.assert_error("FAMILY_FULL", self.engine.manage_family, "merge", family_ip="A", target_family_ip="B")
        self.assertEqual(self.persisted_state(), before)

    def test_rewrites_original_spans_keep_dead_links_and_are_silent_for_other_entries(self):
        for ip in ("FRUIT", "VALIDATION", "SUMMARY", "FOLLOWUP", "OLD"):
            self.family(ip)
        self.create("FRUIT-1")
        self.create("FRUIT-10")
        self.create("OLD-1")
        self.create("SUMMARY-2", explanation="见@FRUIT-1和(@FRUIT-10)，@FRUIT-10x user@FRUIT-1 @OLD-1")
        self.create("FOLLOWUP-1", belief="@SUMMARY-2")
        self.engine.write_entry("delete", "OLD-1")
        self.engine.manage_family("update_topic", family_ip="SUMMARY", topic_description="literal @FRUIT-1")
        before, mru = self.state()
        before_audit = self.engine.admin_log()
        downstream = db_rows(self.path, "SELECT object_id FROM entries WHERE explanation LIKE '见%'")
        pending = self.engine.view_index()["pending_reviews"]
        result = self.engine.manage_family("move_entry", entry_ip="FRUIT-1", target_family_ip="VALIDATION",
                                           target_entry_number=3)
        expected = CONTRACT["auto_rewrite_notice_example"] | {
            "revision": before["revision"] + 1, "pending_reviews_reminder": pending,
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
        self.assertEqual(self.engine.query_family("SUMMARY")["topic_description"], "literal @FRUIT-1")
        self.assertEqual(self.engine.admin_entry("FOLLOWUP-1")["pending_reviews"], [])
        self.assertEqual(self.engine.admin_entry("VALIDATION-3")["inbound_references"], [
            {"entry_ip": "SUMMARY-2", "target_ip": "VALIDATION-3", "field": "explanation",
             "occurrences": 1, "status": "live"},
        ])

    def test_split_rewrites_internal_links_but_emits_notice_only_for_other_entries(self):
        self.family("A")
        self.create("A-1")
        self.create("A-10", explanation="(@A-1) and @A-10x")
        ids = db_rows(self.path, "SELECT object_id FROM entries ORDER BY entry_number")
        result = self.engine.manage_family(
            "split", family_ip="A", new_family_ip="B", topic_description="new", entry_ips=["A-10", "A-1"],
            entry_number_map={"A-1": 2, "A-10": 3},
        )
        self.assertEqual(result["address_mappings"], [{"from": "A-1", "to": "B-2"}, {"from": "A-10", "to": "B-3"}])
        self.assertNotIn("auto_rewritten_references", result)
        self.assertNotIn("auto_rewrite_notice", result)
        self.assertEqual(self.engine.admin_entry("B-3")["explanation"], "(@B-2) and @A-10x")
        self.assertEqual(self.engine.query_family("A"),
                         {"family_ip": "A", "topic_description": "topic A", "entry_count": 0,
                          "entries": [], "pending_reviews": []})
        self.assertEqual(db_rows(self.path, "SELECT object_id FROM entries ORDER BY entry_number"), ids)
        self.assertEqual(self.engine.view_index()["pending_reviews"], [])

    def test_rewrite_limits_collect_unicode_violations_and_reject_entire_batch_atomically(self):
        for ip in ("A", "D"):
            self.family(ip)
        self.create("A-1")
        limits = {"belief": 1000, "evidence_chain": 4000, "explanation": 6000}
        tail = " @A-1"
        capped = {field: ("界🙂" * limit)[:limit - len(tail)] + tail for field, limit in limits.items()}
        self.create("D-1", **capped)
        before = self.persisted_state()
        details = self.assert_error("REWRITE_EXCEEDS_LIMIT", self.engine.manage_family, "rename",
                                    family_ip="A", new_family_ip="LONG", request_id="atomic")
        self.assertEqual(details, {"violations": [
            {"entry_ip": "D-1", "field": field, "resulting_length": limit + 3}
            for field, limit in limits.items()
        ]})
        self.assertEqual(self.persisted_state(), before)
        success = self.engine.manage_family("rename", family_ip="A", new_family_ip="B", request_id="atomic")
        self.assertEqual(len(success["auto_rewritten_references"]), 3)
        deep = self.engine.admin_entry("D-1")
        for field, limit in limits.items():
            self.assertEqual(len(deep[field]), limit)
            self.assertTrue(deep[field].endswith(" @B-1"))


class IdempotencyTests(EngineTestCase):
    def test_receipt_storage_failure_rolls_back_mutation_and_audit(self):
        self.family("A")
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
        self.family("A")
        self.family("B")
        self.create("A-1")
        self.create("B-1", explanation="@A-1")
        args = {"action": "update", "entry_ip": "A-1", "belief": "first", "request_id": "once"}
        first = self.engine.write_entry(**args)
        self.assertEqual(first["pending_reviews_reminder"], [review("B-1", "A-1", ["explanation"])])
        self.engine.write_entry("delete", "A-1")
        before = self.persisted_state()
        replay = self.engine.write_entry(**dict(reversed(list(args.items()))))
        base = {key: value for key, value in first.items() if key != "pending_reviews_reminder"}
        self.assertEqual(replay, base | {"pending_reviews_reminder": [review("B-1", "A-1", ["explanation"], "black")]})
        self.assertEqual(self.persisted_state(), before)
        self.assertEqual(self.assert_error("IDEMPOTENCY_CONFLICT", self.engine.write_entry, **(args | {"belief": "other"})),
                         {"request_id": "once"})
        self.assert_error("IDEMPOTENCY_CONFLICT", self.engine.manage_family, "create", family_ip="C",
                          topic_description="topic", request_id="once")
        self.assertEqual(self.persisted_state(), before)
        self.engine.write_entry("update", "B-1", explanation="clean")
        before = self.persisted_state()
        self.assertEqual(self.engine.write_entry(**args), base)
        self.assertEqual(self.persisted_state(), before)

    def test_nested_object_key_order_is_canonical_but_array_order_is_significant(self):
        self.family("A")
        self.create("A-1")
        self.create("A-2")
        args = {"action": "split", "family_ip": "A", "new_family_ip": "B", "topic_description": "new",
                "entry_ips": ["A-1", "A-2"], "entry_number_map": {"A-1": 4, "A-2": 5}, "request_id": "split-once"}
        receipt = self.engine.manage_family(**args)
        before = self.persisted_state()
        self.assertEqual(self.engine.manage_family(**(args | {"entry_number_map": {"A-2": 5, "A-1": 4}})), receipt)
        self.assert_error("IDEMPOTENCY_CONFLICT", self.engine.manage_family, **(args | {"entry_ips": ["A-2", "A-1"]}))
        self.assertEqual(self.persisted_state(), before)
