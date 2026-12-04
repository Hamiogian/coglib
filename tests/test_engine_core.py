"""Acceptance §VIII.4: entry limits, layered reads, MRU, and snapshot search."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Event
from unittest.mock import patch

from coglib import engine as engine_module, render, store
from coglib.engine import LibraryEngine
from tests import CONTRACT, EngineTestCase, TIMEOUT


class EntryAndIndexTests(EngineTestCase):
    def test_list_reviews_reuses_global_query_without_touching_revision_or_usage(self):
        self.concept("A")
        self.concept("B")
        self.assertEqual(self.engine.list_reviews(), {"pending_reviews": []})
        self.create("A-1")
        self.create("B-1", explanation="@A-1")
        self.engine.write_entry("update", "A-1", confidence="low")
        before = self.state()
        reviews = self.engine.view_index()["pending_reviews"]
        self.assertEqual(self.engine.list_reviews(), {"pending_reviews": [reviews[0] | {
            "downstream_belief": "original belief", "downstream_confidence": "medium",
            "upstream_belief": "original belief", "upstream_confidence": "low",
            "citations": [{"field": "explanation", "excerpt": "@A-1"}],
        }]})
        self.assertEqual(self.state(), before)

    def test_capacity_chosen_numbers_and_write_receipt(self):
        concept = next(example["arguments"] for example in CONTRACT["example_tool_calls"]
                       if example["name"] == "create_concept")
        self.engine.mutate("create_concept", concept)
        args = next(example["arguments"] for example in CONTRACT["example_tool_calls"]
                    if example["name"] == "create_entry")
        receipt = self.engine.mutate("create_entry", args)
        example_result = CONTRACT["example_write_result"]
        expected = example_result | {"revision": 2, "concepts": [example_result["concepts"][0] | {"entry_count": 1}]}
        self.assertEqual(receipt, expected)
        label = f"{concept['concept_ip']} — {concept['name']}"
        self.assertIn(f"concept {label}", render.render_tool_result("create_entry", receipt).splitlines())
        details = self.assert_error("ADDRESS_OCCUPIED", self.create, "FRUIT-1")
        self.assertEqual(details, {"entry_ip": "FRUIT-1", "next_free_entry_ip": "FRUIT-2"})
        for invalid in ("FRUIT-0", "FRUIT-1000000000"):
            self.assert_error("INVALID_ARGUMENT", self.create, invalid)
        numbers = [1, 2, 7, 10, 51, 243, 900, 3000, 70000, 999999999]
        for number in reversed(numbers[1:]):
            receipt = self.create(f"FRUIT-{number}")
        self.assertNotIn("belief_count_most", CONTRACT["render_texts"])
        before = self.persisted_state()
        self.assertEqual(self.assert_error("CONCEPT_FULL", self.create, "FRUIT-3"),
                         {"concept_ip": "FRUIT"})
        self.assertEqual(self.persisted_state(), before)
        family = self.engine.query_concept("FRUIT")
        for tool, payload, expected_line in (
            ("create_entry", receipt, f"concept {label}"),
            ("view_index", self.engine.view_index(), f"## {label}"),
            ("view_index", self.engine.view_index([]), f"- {label}: {concept['understanding']}"),
            ("query_concept", family, f"## {label}"),
        ):
            with self.subTest(tool=tool, line=expected_line):
                text = render.render_tool_result(tool, payload)
                self.assertIn(expected_line, text.splitlines())
                self.assertNotRegex(text, r"\(\d+ beliefs?\)")
        self.assertEqual(family["entry_count"], 10)
        self.assertEqual([row["entry_ip"] for row in family["entries"]], [f"FRUIT-{n}" for n in numbers])
        self.engine.write_entry("delete", "FRUIT-7")
        self.create("FRUIT-3")
        self.assertEqual(self.engine.query_concept("FRUIT")["entry_count"], 10)

    def test_occupied_address_suggests_the_smallest_available_number_skipping_black_locks(self):
        self.concept("A")
        self.create("A-1")
        self.create("A-2")
        self.create("A-4", explanation="@A-2")
        self.engine.mutate("delete_entry", {"entry_ip": "A-2"})
        details = self.assert_error("ADDRESS_OCCUPIED", self.create, "A-4")
        self.assertEqual(details, {"entry_ip": "A-4", "next_free_entry_ip": "A-3"})
        self.create(details["next_free_entry_ip"])

    def test_nonblank_exact_code_point_limits_and_confidence(self):
        self.concept("A")
        prose = {field: "知🙂" * (limit // 2) for field, limit in
                 (("belief", 1000), ("explanation", 6000), ("evidence_chain", 4000))}
        self.assertEqual(self.create("A-1", **prose)["field_lengths"],
                         {"belief": 1000, "explanation": 6000, "evidence_chain": 4000})
        before = self.persisted_state()
        for field, text in prose.items():
            for bad in ("", " \t\n　", text + "🙂"):
                with self.subTest(field=field, length=len(bad)):
                    self.assert_error("INVALID_ARGUMENT", self.create, "A-2", **{field: bad})
                    self.assert_error("INVALID_ARGUMENT", self.engine.write_entry, "update", "A-1", **{field: bad})
        self.assert_error("INVALID_ARGUMENT", self.engine.manage_concept, "update",
                          concept_ip="A", name="A", understanding="  ")
        self.assert_error("INVALID_ARGUMENT", self.create, "A-2", confidence="High")
        self.assert_error("INVALID_ARGUMENT", self.engine.write_entry, "update", "A-1", confidence="high ")
        self.assertEqual(self.persisted_state(), before)
        for confidence in ("high", "medium", "low"):
            self.engine.write_entry("update", "A-1", confidence=confidence)
            entry = self.engine.query_entry("A-1")
            self.assertEqual({field: entry[field] for field in prose}, prose)
            self.assertEqual(entry["confidence"], confidence)

    def test_index_global_mru_sort_default_layers_override_and_reviews(self):
        families = "ABCDEFGHIJKLMNOPQ"
        # Keep this structured index assertion within one rendered part.
        beliefs = {ip: f"{ip} " + "认识🙂" * 40 for ip in families}
        for ip in families:
            self.concept(ip, f"theme {ip}")
            self.create(f"{ip}-1", belief=beliefs[ip], confidence="high", **(
                {"explanation": "see @A-1"} if ip == "B" else {}
            ))
        beliefs["A"] += " revised"
        self.engine.write_entry("update", "A-1", belief=beliefs["A"])
        self.engine.manage_concept("move_entry", entry_ip="B-1", target_concept_ip="A", target_entry_number=2)
        before = self.state()
        self.assertEqual(before[1]["A"], before[1]["B"])
        ordered = ["A", "B", *reversed(families[2:])]
        default = self.engine.view_index()
        self.assertEqual(set(default), {"goal", "diary", "focus", "library_id", "library_name", "concepts", "pending_reviews"})
        self.assertEqual((default["library_id"], default["library_name"]), ("L-ACCEPTANCE", "Acceptance"))
        self.assertEqual([row["concept_ip"] for row in default["concepts"]], ordered)
        reviews = [{"entry_ip": "A-2", "target_ip": "A-1", "fields": ["explanation"],
                    "event": "updated", "level": "grey"}]
        self.assertEqual(default["pending_reviews"], reviews)
        for position, row in enumerate(default["concepts"]):
            ip = row["concept_ip"]
            expected = {"concept_ip": ip, "name": ip, "understanding": f"theme {ip}",
                        "entry_count": {"A": 2, "B": 0}.get(ip, 1)}
            if position < 15:
                expected["related_concepts"] = []
                entries = {"A": [("A-1", "A"), ("A-2", "B")], "B": []}.get(ip, [(f"{ip}-1", ip)])
                expected["entries"] = [
                    {"entry_ip": entry_ip, "belief": beliefs[original_ip], "confidence": "high",
                     "has_pending_reviews": entry_ip == "A-2"}
                    for entry_ip, original_ip in entries
                ]
            self.assertEqual(row, expected)
        for selection in (["C", "A"], []):
            with self.subTest(selection=selection):
                override = self.engine.view_index(selection)
                self.assertEqual([row["concept_ip"] for row in override["concepts"]],
                                 selection + [ip for ip in ordered if ip not in selection])
                self.assertEqual([row["concept_ip"] for row in override["concepts"] if "entries" in row], selection)
                self.assertEqual(override["pending_reviews"], reviews)
                if selection:
                    self.assertEqual(override["concepts"][0]["entries"][0]["belief"], beliefs["C"])
        self.assertEqual(self.state(), before)


class MRUTests(EngineTestCase):
    def assert_mru(self, operation, *, touched=(), content=False, removed=()):
        before_meta, before_families = self.state()
        receipt = operation()
        after_meta, after_families = self.state()
        expected_meta = before_meta | {
            "revision": before_meta["revision"] + int(content),
            "content_generation": before_meta["content_generation"] + int(content),
            "last_used_seq": before_meta["last_used_seq"] + bool(touched),
        }
        expected_families = {ip: seq for ip, seq in before_families.items() if ip not in removed}
        expected_families.update(dict.fromkeys(touched, expected_meta["last_used_seq"]))
        self.assertEqual(after_meta, expected_meta)
        self.assertEqual(after_families, expected_families)
        return receipt

    def test_reads_failures_noops_ack_and_replay_mru_matrix(self):
        self.concept("A")
        self.create("A-1")
        self.concept("B")
        self.create("B-1", explanation="@A-1")
        args = {"action": "update", "entry_ip": "A-1", "belief": "changed", "request_id": "once"}
        self.assert_mru(lambda: self.engine.write_entry(**args), touched=("A",), content=True)
        for read, ip in ((self.engine.query_concept, "B"), (self.engine.query_entry, "B-1")):
            for repeat in range(2):
                with self.subTest(read=read.__name__, repeat=repeat):
                    receipt = self.assert_mru(lambda: read(ip), touched=("B",))
                    self.assertEqual(receipt["pending_reviews"][0]["target_ip"], "A-1")
        for operation in (
            self.engine.view_index,
            lambda: self.engine.search_entries("changed"),
            lambda: self.engine.write_entry("update", "A-1", belief="changed"),
            lambda: self.engine.write_entry(**args),
            lambda: self.engine.manage_concept("update", concept_ip="A", name="A", understanding="topic A"),
            lambda: self.engine.manage_concept("move_entry", entry_ip="A-1", target_concept_ip="A"),
            lambda: self.engine.write_entry("ack_review", "B-1", reason="The premise still holds."),
        ):
            self.assert_mru(operation)
        before = self.persisted_state()
        for code, operation, arguments in (
            ("ENTRY_NOT_FOUND", self.engine.query_entry, ("B-8",)),
            ("CONCEPT_NOT_FOUND", self.engine.query_concept, ("C",)),
            ("ADDRESS_OCCUPIED", self.create, ("A-1",)),
            ("CONCEPT_EXISTS", self.concept, ("A",)),
            ("CONCEPT_NOT_EMPTY", self.engine.manage_concept, ("delete",)),
            ("REVIEW_NOT_FOUND", self.engine.write_entry, ("ack_review", "B-1")),
        ):
            with self.subTest(code=code):
                kwargs = {"CONCEPT_NOT_EMPTY": {"concept_ip": "A"},
                          "REVIEW_NOT_FOUND": {"reason": "The premise still holds."}}.get(code, {})
                self.assert_error(code, operation, *arguments, **kwargs)
                self.assertEqual(self.persisted_state(), before)

    def test_actual_writes_touch_only_direct_live_concepts(self):
        self.assert_mru(lambda: self.concept("A"), touched=("A",), content=True)
        self.concept("B")
        self.concept("C")
        self.assert_mru(lambda: self.create("A-1"), touched=("A",), content=True)
        self.create("C-1", explanation="@A-1")
        self.assert_mru(lambda: self.engine.write_entry("update", "A-1", confidence="low"),
                        touched=("A",), content=True)
        self.assert_mru(lambda: self.engine.manage_concept("update", concept_ip="A", name="A", understanding="new"),
                        touched=("A",), content=True)
        self.assert_mru(lambda: self.engine.manage_concept("readdress", concept_ip="A", new_concept_ip="AA"),
                        touched=("AA",), content=True, removed=("A",))
        self.assert_mru(lambda: self.engine.manage_concept("move_entry", entry_ip="AA-1", target_concept_ip="B"),
                        touched=("AA", "B"), content=True)
        self.assert_mru(lambda: self.engine.manage_concept(
            "differentiate", concept_ip="B", new_concept_ip="BB", entry_ips=["B-1"], name="BB", understanding="differentiate"),
            touched=("B", "BB"), content=True)
        self.assert_mru(lambda: self.engine.manage_concept("merge", concept_ip="BB", target_concept_ip="AA"),
                        touched=("AA",), content=True, removed=("BB",))
        self.assert_mru(lambda: self.engine.write_entry("delete", "AA-1"), touched=("AA",), content=True)
        self.assert_mru(lambda: self.engine.manage_concept("delete", concept_ip="AA"),
                        content=True, removed=("AA",))


class SearchTests(EngineTestCase):
    def hit_ips(self, result):
        return [hit["entry_ip"] for hit in result["results"]]

    def test_all_seven_fields_in_folded_concepts_with_full_summary_and_labelled_fragments(self):
        self.concept("FOLD", "orchard", name="Grove")
        self.create("FOLD-19", belief="Report: MiXeD  CaSe Ä", confidence="high",
                    explanation="前" * 150 + "modelterm" + "后" * 150, evidence_chain="evidenceterm")
        for ip in "ABCDEFGHIJKLMNOP":
            self.concept(ip)
        folder = self.engine.view_index()["concepts"][-1]
        self.assertEqual(folder, {"concept_ip": "FOLD", "name": "Grove", "understanding": "orchard", "entry_count": 1})
        before = self.state()
        for needle, fields in (
            ("-19", ["entry_ip"]), ("fold", ["entry_ip", "concept_ip"]),
            ("GROVE", ["name"]), ("ORCHARD", ["understanding"]), ("mIXEd  CASE", ["belief"]),
            ("modelterm", ["explanation"]), ("evidenceterm", ["evidence_chain"]),
        ):
            with self.subTest(needle=needle):
                result = self.engine.search_entries(needle)
                self.assertEqual(self.hit_ips(result), ["FOLD-19"])
                hit, = result["results"]
                self.assertEqual(set(hit), {"entry_ip", "concept_ip", "belief", "confidence",
                                            "matched_fields", "fragments"})
                self.assertEqual(hit["matched_fields"], fields)
                self.assertEqual(hit["concept_ip"], "FOLD")
                self.assertEqual(hit["belief"], "Report: MiXeD  CaSe Ä")
                self.assertEqual(hit["confidence"], "high")
                if fields == ["explanation"]:
                    fragment, = hit["fragments"]
                    self.assertEqual(fragment["field"], "explanation")
                    self.assertTrue(fragment["text"].startswith("…"))
                    self.assertTrue(fragment["text"].endswith("…"))
                    self.assertIn(needle, fragment["text"])
                elif fields == ["evidence_chain"]:
                    self.assertEqual(hit["fragments"], [{"field": "evidence_chain", "text": "evidenceterm"}])
                else:
                    self.assertEqual(hit["fragments"], [])
        for needle in ("mixed case", "  mixed  case", "mixed  case  ", "ä"):
            self.assertEqual(self.hit_ips(self.engine.search_entries(needle)), [])
        self.assertEqual(self.hit_ips(self.engine.search_entries("Ä")), ["FOLD-19"])
        self.assertEqual(self.hit_ips(self.engine.search_entries("MiXeD\tORCHARD\n mixed modelTERM",
                                                                 mode="all_terms")), ["FOLD-19"])
        self.assertEqual(self.hit_ips(self.engine.search_entries("mixed unknown", mode="all_terms")), [])
        self.assertEqual(self.state(), before)

    def test_stable_numeric_paging_exact_filters_and_cursor_query_binding(self):
        families = "FEDCBA"
        numbers = [1, 2, 4, 7, 9, 10, 12, 20, 35, 99]
        for ip in families:
            self.concept(ip)
            for number in reversed(numbers):
                self.create(f"{ip}-{number}", belief="Needle and hay")
        ordered = [f"{ip}-{number}" for ip in reversed(families) for number in numbers]
        before, audit = self.state(), self.engine.admin_log()
        page = self.engine.search_entries("NEEDLE")
        self.assertEqual(self.hit_ips(page), ordered[:5])
        cursor = page["cursor"]
        self.assertEqual(cursor, self.engine.search_entries("needle")["cursor"])
        seen = self.hit_ips(page)
        while page["cursor"] is not None and len(seen) < len(ordered):
            self.assertRegex(page["cursor"], r"^[0123456789ABCDEFGHJKMNPQRSTVWXYZ]{10}\Z")
            page = self.engine.search_entries("needle", cursor=f'  "{page["cursor"].lower()}"\n')
            self.assertEqual(len(page["results"]), 5)
            seen.extend(self.hit_ips(page))
        self.assertEqual(seen, ordered)
        self.assertIsNone(page["cursor"])
        self.assertEqual((self.state(), self.engine.admin_log()), (before, audit))

        page = self.engine.search_entries("needle", limit=50)
        self.assertEqual(self.hit_ips(page), ordered[:50])
        tail = self.engine.search_entries("needle", limit=50, cursor=page["cursor"])
        self.assertEqual(tail["cursor"], None)
        self.assertEqual(self.hit_ips(tail), ordered[50:])
        self.assertEqual(self.hit_ips(self.engine.search_entries("needle", concept_ip="B")), ordered[10:15])
        self.assertEqual(self.hit_ips(self.engine.search_entries("needle", entry_ip="B-12")), ["B-12"])
        self.assertEqual(self.hit_ips(self.engine.search_entries("needle", concept_ip="A", entry_ip="B-12")), [])
        self.assertEqual(self.hit_ips(self.engine.search_entries("needle", entry_ip="B-1")), ["B-1"])

        self.assert_error("INVALID_CURSOR", self.engine.search_entries, "needle", cursor="%%%")
        replacement = "A" if cursor[5] != "A" else "B"
        self.assert_error("INVALID_CURSOR", self.engine.search_entries, "needle",
                          cursor=cursor[:5] + replacement + cursor[6:])
        for query, kwargs in (("needle ", {}), ("needle", {"mode": "all_terms"}),
                              ("needle", {"concept_ip": "A"}), ("needle", {"entry_ip": "B-1"}),
                              ("needle", {"limit": 50})):
            with self.subTest(query=query, kwargs=kwargs):
                self.assert_error("STALE_CURSOR", self.engine.search_entries, query, cursor=cursor, **kwargs)
        other_path = self.workspace / "other.db"
        store.backup_sqlite_db(self.path, other_path)
        with store.transaction(other_path, write=True) as db:
            store.set_meta(db, "library_id", "OTHER-LIBRARY")
        other = LibraryEngine(other_path, "OTHER-LIBRARY")
        self.assert_error("STALE_CURSOR", other.search_entries, "needle", cursor=cursor)
        and_cursor = self.engine.search_entries("HAY\t Needle hay", mode="all_terms")["cursor"]
        self.assertEqual(self.hit_ips(self.engine.search_entries(" needle\n hay ", mode="all_terms", cursor=and_cursor)),
                         ordered[5:10])

    def test_search_generation_changes_for_each_search_visible_mutation(self):
        self.concept("A")
        self.concept("B")
        self.create("A-1")
        self.create("A-2")
        self.create("B-1", explanation="@A-1")
        steps = (
            ("belief", lambda: self.engine.write_entry("update", "A-1", belief="new belief")),
            ("explanation", lambda: self.engine.write_entry("update", "A-1", explanation="new explanation")),
            ("evidence", lambda: self.engine.write_entry("update", "A-1", evidence_chain="new evidence")),
            ("confidence", lambda: self.engine.write_entry("update", "A-1", confidence="high")),
            ("topic", lambda: self.engine.manage_concept("update", concept_ip="A", name="A", understanding="new topic")),
            ("create", lambda: self.create("A-3")),
            ("delete", lambda: self.engine.write_entry("delete", "A-3")),
            ("address", lambda: self.engine.manage_concept("move_entry", entry_ip="A-2", target_concept_ip="B")),
            ("auto rewrite", lambda: self.engine.manage_concept("readdress", concept_ip="A", new_concept_ip="AA")),
        )
        for name, mutate in steps:
            with self.subTest(mutation=name):
                generation = self.state()[0]["content_generation"]
                cursor = self.engine.search_entries("original", limit=1)["cursor"]
                self.assertIsNotNone(cursor)
                receipt = mutate()
                self.assertEqual(self.state()[0]["content_generation"], generation + 1)
                self.assert_error("STALE_CURSOR", self.engine.search_entries, "original", limit=1, cursor=cursor)
                if name == "auto rewrite":
                    self.assertTrue(receipt["auto_rewritten_references"])
                    self.assertEqual(self.hit_ips(self.engine.search_entries("@AA-1")), ["B-1"])
                    self.assertEqual(self.hit_ips(self.engine.search_entries("@A-1")), [])

        cursor = self.engine.search_entries("original", limit=1)["cursor"]
        generation = self.state()[0]["content_generation"]
        self.engine.query_entry("B-1")
        self.engine.write_entry("ack_review", "B-1", reason="The revised basis supports the claim.")
        self.assertEqual(self.state()[0]["content_generation"], generation)
        self.assertEqual(len(self.engine.search_entries("original", limit=1, cursor=cursor)["results"]), 1)

    def test_cursor_validation_and_page_share_one_snapshot_during_a_wal_commit(self):
        self.concept("A")
        for number in (2, 3, 4):
            self.create(f"A-{number}", belief="searchable")
        args = {"query": "searchable", "limit": 1}
        cursor = self.engine.search_entries(**args)["cursor"]
        validated, writer_attempted = Event(), Event()
        decode = engine_module._decode_cursor

        def pause_after_validation(db, encoded, binding):
            offset = decode(db, encoded, binding)
            validated.set()
            self.assertTrue(writer_attempted.wait(TIMEOUT))
            return offset

        # Paging reserves the writer until both the page and its next cursor are complete.
        with closing(sqlite3.connect(self.path, timeout=0)) as writer:
            self.assertEqual(writer.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            with (patch.object(engine_module, "_decode_cursor", side_effect=pause_after_validation),
                  ThreadPoolExecutor(max_workers=1) as executor):
                page = executor.submit(self.engine.search_entries, **args, cursor=cursor)
                try:
                    self.assertTrue(validated.wait(TIMEOUT), "Search never reached cursor validation")
                    with self.assertRaises(sqlite3.OperationalError) as blocked:
                        writer.execute("BEGIN IMMEDIATE")
                    self.assertEqual(blocked.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
                finally:
                    writer_attempted.set()
                self.create("A-1", belief="searchable")
                old_page = page.result(timeout=TIMEOUT)

        self.assertEqual(self.hit_ips(old_page), ["A-3"])
        self.assertEqual(self.hit_ips(self.engine.search_entries(**args)), ["A-1"])
        self.assert_error("STALE_CURSOR", self.engine.search_entries, **args, cursor=old_page["cursor"])
