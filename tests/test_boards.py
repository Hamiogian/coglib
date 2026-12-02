"""The v2.2 boards through the engine, renderer and bound tool dispatch."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
import json
import os
from threading import Event
from unittest.mock import patch

from coglib import admin_cli, daemon, render, store
from coglib.engine import LibraryEngine
from coglib.registry import Registry
from tests import CONTRACT, EngineTestCase, IsolatedTestCase, db_rows

TEXTS = CONTRACT["board_texts"]
RENDER_TEXTS = CONTRACT["render_texts"]
REASONS = CONTRACT["error_contract"]["invalid_argument_reasons"]


def index_heading(expanded, folded):
    return "# Cognitive library Acceptance — " + RENDER_TEXTS["index_heading_counts"].format(
        total=expanded + folded, expanded=expanded, folded=folded,
    )


class BoardTests(EngineTestCase):
    def write(self, text, **extra):
        return self.engine.mutate("write_diary", {"text": text, **extra})

    def edit(self, old, new, **extra):
        return self.engine.mutate("edit_diary", {"old_text": old, "new_text": new, **extra})

    def close(self, **extra):
        return self.engine.mutate("close_diary", extra)

    def set_focus(self, ips, **extra):
        return self.engine.mutate("set_focus", {"concept_ips": ips, **extra})

    def test_focus_replace_clear_retry_and_validation_are_atomic(self):
        for ip in ("METHOD", "BUG", "PLAN"):
            self.concept(ip)
        meta, usage = self.state()
        original = ["PLAN", "METHOD"]
        first = self.set_focus(original, request_id="first")
        self.assertEqual(first, {"concept_ips": original})
        self.assertEqual(render.render_tool_result("set_focus", first),
                         TEXTS["set_focus_receipt"].format(concept_ips=", ".join(original)))
        self.assertEqual(self.engine.view_index()["focus"], original)
        self.set_focus(["BUG"])
        self.assertEqual(self.engine.admin_inspect()["focus"], ["BUG"])
        before = self.persisted_state()
        details = self.assert_error("CONCEPT_NOT_FOUND", self.set_focus, ["PLAN", "METHO", "GONE"], request_id="bad")
        self.assertEqual(details, {"concept_ip": "METHO", "similar": ["METHOD"]})
        self.assert_error("INVALID_ARGUMENT", self.set_focus, ["BUG", "BUG"])
        self.assert_error("INVALID_ARGUMENT", self.set_focus, list("ABCDEFGHIJK"))
        self.assert_error("IDEMPOTENCY_CONFLICT", self.set_focus, original[::-1], request_id="first")
        self.assertEqual(self.set_focus(original, request_id="first"), first)
        self.assertEqual(self.persisted_state(), before)
        cleared = self.set_focus([])
        self.assertEqual(render.render_tool_result("set_focus", cleared), TEXTS["set_focus_cleared_receipt"])
        self.assertEqual(self.engine.view_index()["focus"], [])
        self.assertEqual(self.state(), (meta | {"focus_revision": meta["focus_revision"] + 3}, usage))
        self.assertTrue(all(row["summary"] == {} for row in self.engine.admin_log() if row["tool"] == "set_focus"))

    def test_focus_follows_readdress_merge_and_delete_in_place(self):
        for ip in "ABCD":
            self.concept(ip)
        self.set_focus(["B", "A", "C"])
        change = self.engine.manage_concept
        change("readdress", concept_ip="A", new_concept_ip="X")
        self.assertEqual(self.engine.view_index()["focus"], ["B", "X", "C"])
        change("merge", concept_ip="X", target_concept_ip="D")
        self.assertEqual(self.engine.view_index()["focus"], ["B", "D", "C"])
        change("merge", concept_ip="B", target_concept_ip="C")
        self.assertEqual(self.engine.view_index()["focus"], ["D", "C"])
        change("delete", concept_ip="D")
        self.assertEqual(self.engine.view_index()["focus"], ["C"])

    def test_failed_merge_rolls_back_focus_transfer(self):
        for ip in "AB":
            self.concept(ip)
        self.set_focus(["A"])
        with store.transaction(self.path, write=True) as db:
            db.execute("""CREATE TRIGGER stop_merge BEFORE DELETE ON families
                          BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        before = self.persisted_state()
        self.assert_error("STORAGE_ERROR", self.engine.manage_concept, "merge", concept_ip="A", target_concept_ip="B")
        self.assertEqual(self.persisted_state(), before)

    def test_differentiate_and_close_diary_keep_focus(self):
        self.concept("A")
        self.create("A-1")
        self.set_focus(["A"])
        self.engine.manage_concept("differentiate", concept_ip="A", new_concept_ip="B", name="B",
                                   understanding="topic B", entry_ips=["A-1"])
        self.assertEqual(self.engine.view_index()["focus"], ["A"])
        self.write("carry")
        self.close()
        self.assertEqual(self.engine.view_index()["focus"], ["A"])

    def test_focus_and_explicit_expansion_order_counts_and_placement(self):
        ips = list("ABCDEFGHIJKLMNOPQR")
        for ip in ips:
            self.concept(ip)
        # A and B are the least recent; the two most recent tie and must sort by IP.
        self.engine.manage_concept("relate", concept_ip="R", other_concept_ip="Q")
        recent = ["Q", "R", *reversed(ips[:-2])]
        focus = ["B", "A"]
        block = TEXTS["index_focus"].format(concept_ips=", ".join(focus))
        for named, selection, expanded in (
            ([], None, recent[:15]),
            (focus, None, focus + recent[:13]),
            (focus, ["M", "C"], ["M", "C"]),
            (focus, [], []),
        ):
            with self.subTest(focus=named, selection=selection):
                self.set_focus(named)
                index = self.engine.view_index(selection)
                folded = [ip for ip in recent if ip not in expanded]
                self.assertEqual([r["concept_ip"] for r in index["concepts"] if "entries" in r], expanded)
                self.assertEqual([r["concept_ip"] for r in index["concepts"] if "entries" not in r], folded)
                text = render.render_tool_result("view_index", index)
                self.assertIn(index_heading(len(expanded), len(folded)), text)
                boards = "\n\n".join((TEXTS["index_goal_empty"], TEXTS["index_diary_empty"],
                                      block if named else TEXTS["index_focus_empty"]))
                self.assertIn(boards + "\n\n", text)
                # Each concept's understanding is visible in both its full and folded form.
                positions = [text.index("topic " + ip, text.index(boards) + len(boards)) for ip in expanded + folded]
                self.assertEqual(positions, sorted(positions))

    def test_oversized_focus_stays_whole_at_small_part_budget(self):
        ip = "A" * 2048
        self.concept(ip, "topic", name="A")
        self.set_focus([ip])
        block = TEXTS["index_focus"].format(concept_ips=ip)
        for selection in (None, []):
            with self.subTest(selection=selection):
                page = self.engine.view_index(selection, part_bytes=2048)
                bodies = [page["body"]]
                while page["cursor"]:
                    page = self.engine.view_index(cursor=page["cursor"], part_bytes=2048)
                    bodies.append(page["body"])
                self.assertEqual(bodies[1], block)
                self.assertTrue(bodies[0].endswith(TEXTS["index_diary_empty"]))
                self.assertEqual("\n\n".join(bodies).count(block), 1)

    def test_focus_changes_stale_default_and_explicit_cursors_even_if_expansion_matches(self):
        self.concept("A")
        self.write("x" * 2100)
        self.set_focus(["A"], request_id="first")
        cursors = [self.engine.view_index(selection, part_bytes=2048)["cursor"] for selection in (None, ["A"], [])]
        self.set_focus(["A"])
        for cursor in cursors:
            self.assertEqual(self.engine.view_index(cursor=cursor, part_bytes=2048)["part"], 2)
        self.set_focus([])
        self.set_focus(["A"], request_id="first")
        for cursor in cursors:
            self.assert_error("STALE_CURSOR", self.engine.view_index, cursor=cursor, part_bytes=2048)
        self.set_focus(["A"])
        for cursor in cursors:
            self.assert_error("STALE_CURSOR", self.engine.view_index, cursor=cursor, part_bytes=2048)

    def test_default_cursor_rechecks_recency_after_the_focused_concepts(self):
        for ip in "ABC":
            self.concept(ip)
        self.set_focus(["A"])
        self.write("x" * 2100)
        default = self.engine.view_index(part_bytes=2048)["cursor"]
        explicit = self.engine.view_index(["A", "C", "B"], part_bytes=2048)["cursor"]
        self.engine.query_concept("B")
        self.assert_error("STALE_CURSOR", self.engine.view_index, cursor=default, part_bytes=2048)
        self.assertEqual(self.engine.view_index(cursor=explicit, part_bytes=2048)["part"], 2)

    def test_append_edit_and_remove_preserve_exact_text(self):
        self.write("a\nb\n")
        self.write("a")
        self.write("  @MISSING-1\r\n\n")
        self.assertEqual(self.engine.read_diary()["lines"], ["a", "b", "a", "  @MISSING-1\r", ""])
        before = self.persisted_state()
        self.assert_error("DIARY_TEXT_NOT_FOUND", self.edit, "missing", "")
        self.assert_error("DIARY_TEXT_AMBIGUOUS", self.edit, "a", "c")
        self.assert_error("INVALID_ARGUMENT", self.edit, "", "c")
        self.assert_error("INVALID_ARGUMENT", self.write, "  ")
        self.assert_error("INVALID_ARGUMENT", self.write, "a" * 6001)
        self.assert_error("INVALID_ARGUMENT", self.edit, "b", "a" * 6001)
        self.assertEqual(self.persisted_state(), before)
        self.edit("b", " ")
        self.edit("  ", "")
        self.edit("a\n \na", "")
        self.assertEqual(db_rows(self.path, "SELECT text FROM diary_pages"), [("@MISSING-1\r\n\n",)])
        self.edit("@MISSING-1\r\n\n", "aaa")
        self.assert_error("DIARY_TEXT_AMBIGUOUS", self.edit, "aa", "b")
        self.edit("aaa", "")
        self.assertEqual(self.engine.read_diary()["total"], 0)

    def test_read_is_readonly_with_empty_and_invalid_ranges(self):
        before = self.path.read_bytes()
        result = self.engine.read_diary()
        self.assertEqual(result, {"first": 0, "last": 0, "total": 0, "lines": []})
        self.assertEqual(render.render_tool_result("read_diary", result), "\n".join((
            TEXTS["read_diary_open"].format(first=0, last=0, total=0),
            TEXTS["read_diary_close"],
        )))
        for start, expected in ((2, REASONS["from_line_out_of_range"].format(total=0)),
                                (0, REASONS["below_minimum"].format(minimum=1))):
            details = self.assert_error("INVALID_ARGUMENT", self.engine.read_diary, start)
            self.assertEqual(details, {"field": "arguments.from_line", "reason": expected})
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.workspace.iterdir()), [self.path])

    def test_read_pages_use_utf8_line_bytes_and_always_return_one_whole_line(self):
        lines = ["界" * 2000, "é" * 1096, "🙂" * 2500, "", "last"]
        for line in lines[:3]:
            self.write(line)
        self.write("\nlast\n")
        for start, end in ((1, 2), (3, 3), (4, 5), (5, 5)):
            with self.subTest(start=start):
                result = self.engine.read_diary(start)
                self.assertEqual(result["lines"], lines[start - 1:end])
                self.assertEqual((result["first"], result["last"], result["total"]), (start, end, 5))
                expected = [
                    TEXTS["read_diary_open"].format(first=start, last=end, total=5),
                    *(f"{n}\t{line}" for n, line in enumerate(lines[start - 1:end], start)),
                    TEXTS["read_diary_close"],
                ]
                if end < 5:
                    self.assertEqual(result["next_line"], end + 1)
                    expected.append(TEXTS["read_diary_more"].format(next_line=end + 1))
                else:
                    self.assertNotIn("next_line", result)
                self.assertEqual(render.render_tool_result("read_diary", result), "\n".join(expected))
        details = self.assert_error("INVALID_ARGUMENT", self.engine.read_diary, 6)
        self.assertEqual(details["reason"], REASONS["from_line_out_of_range"].format(total=5))

    def test_close_checks_empty_and_fallback_and_preserves_exact_text(self):
        self.engine = LibraryEngine(self.path, "L-ACCEPTANCE", trigger_bytes=2048, fallback_bytes=1024)
        self.assert_error("DIARY_EMPTY", self.close)
        self.write("x")
        self.edit("x", "\n \t" * 500)
        self.assert_error("DIARY_EMPTY", self.close)
        kept = "é" * 509 + "尾\r\n\n"
        self.assertEqual(len(kept.encode()), 1024)
        self.edit("\n \t" * 500, kept + "x")
        before = self.persisted_state()
        self.assertEqual(self.assert_error("DIARY_NOT_ABSORBED", self.close),
                         {"page_size": "1.0 KB", "fall_back": "1.0 KB"})
        self.assertEqual(self.persisted_state(), before)
        self.edit(kept + "x", kept)
        self.assertEqual(render.render_tool_result("close_diary", self.close()), TEXTS["close_diary_receipt"])
        rows = db_rows(self.path, "SELECT page, text, opened_at, closed_at FROM diary_pages ORDER BY page")
        archived, opened = rows
        self.assertEqual(archived[:2], (1, kept))
        self.assertEqual(opened, (2, kept, archived[3], None))
        for stamp in archived[2:]:
            self.assertIsNotNone(datetime.fromisoformat(stamp).utcoffset())
        self.assertEqual(self.engine.view_index()["diary"]["text"], kept)

    def test_index_and_receipts_at_notice_boundaries(self):
        # limit = 8192; the firm tone begins once the page is past the trigger and within 1024 bytes of the limit.
        self.engine = LibraryEngine(self.path, "L-ACCEPTANCE", trigger_bytes=1024, buffer_bytes=7168,
                                    fallback_bytes=512)
        self.engine.mutate("set_goal", {"text": "line 1\n{goal}"})
        cases = [
            (1024, "write_diary", {"text": "é" * 512}, None),
            (1025, "edit_diary", {"old_text": "é" * 512, "new_text": "x" + "é" * 512}, "absorb_invitation"),
            (4000, "write_diary", {"text": "y" * 2974}, "absorb_invitation"),
            (7168, "write_diary", {"text": "w" * 3167}, "absorb_invitation"),
            (7169, "edit_diary", {"old_text": "x", "new_text": "xx"}, "absorb_now"),
            (7171, "write_diary", {"text": "z"}, "absorb_now"),
        ]
        for size, tool, args, notice in cases:
            with self.subTest(size=size):
                receipt = self.engine.mutate(tool, args)
                index = self.engine.view_index()
                page = index["diary"]["text"]
                self.assertEqual(len(page.encode()), size)
                suffix = "\n" + TEXTS[notice].format(size=f"{size / 1024:.1f} KB", limit="8.0 KB",
                                                     fallback="0.5 KB") if notice else ""
                self.assertEqual(render.render_tool_result(tool, receipt), TEXTS[tool + "_receipt"] + suffix)
                block = TEXTS["index_goal"].format(goal="line 1\n{goal}") + "\n\n" + TEXTS["index_diary_heading"]
                self.assertIn(block + "\n" + page + suffix + "\n\n", render.render_tool_result("view_index", index))

    def test_limit_rejects_only_growth_and_ready_to_close_tracks_each_page(self):
        self.engine = LibraryEngine(self.path, "L-ACCEPTANCE", trigger_bytes=2048, buffer_bytes=1024,
                                    fallback_bytes=512)
        text = "é" * 1536
        self.assertEqual(self.write(text)["size_bytes"], 3072)
        before = self.persisted_state()
        for operation, args in ((self.write, ("a" * 1024,)), (self.edit, (text, "界" * 1400))):
            self.assertEqual(self.assert_error("DIARY_FULL", operation, *args),
                             {"page_size": "3.0 KB", "limit": "3.0 KB", "fall_back": "0.5 KB"})
        self.assertEqual(self.persisted_state(), before)

        # A smaller workspace limit can put an existing page over the limit.
        self.engine = LibraryEngine(self.path, "L-ACCEPTANCE", trigger_bytes=1024, buffer_bytes=128,
                                    fallback_bytes=512)
        self.edit(text, "a" * 3072)
        self.edit("a" * 3072, "b" * 2500)
        almost_ready = self.edit("b" * 2500, "c" * 513)
        self.assertEqual(render.render_tool_result("edit_diary", almost_ready), TEXTS["edit_diary_receipt"])
        receipt = self.edit("c" * 513, "d" * 512)
        ready = TEXTS["ready_to_close"].format(size="0.5 KB", fallback="0.5 KB")
        self.assertEqual(render.render_tool_result("edit_diary", receipt), TEXTS["edit_diary_receipt"] + "\n" + ready)
        self.close()
        ordinary = self.edit("d" * 512, "kept")
        self.assertEqual(render.render_tool_result("edit_diary", ordinary), TEXTS["edit_diary_receipt"])

    def test_small_buffer_near_limit_index_and_receipt(self):
        self.engine = LibraryEngine(self.path, "L-ACCEPTANCE", trigger_bytes=7000, buffer_bytes=2000,
                                    fallback_bytes=512)
        receipt = self.write("x" * 3001)
        self.assertNotIn("The diary page", render.render_tool_result("view_index", self.engine.view_index()))
        self.assertEqual(render.render_tool_result("write_diary", receipt), TEXTS["write_diary_receipt"])
        receipt = self.write("y" * 4998)
        notice = TEXTS["absorb_now"].format(size="7.8 KB", limit="8.8 KB", fallback="0.5 KB")
        first = self.engine.view_index()
        whole = render.render_tool_result("view_index", first)
        if first.get("cursor"):
            whole += render.render_tool_result("view_index", self.engine.view_index(cursor=first["cursor"]))
        self.assertIn(notice, whole)
        self.assertEqual(render.render_tool_result("write_diary", receipt), TEXTS["write_diary_receipt"] + "\n" + notice)

    def assert_index_parts(self, bodies, **arguments):
        before = self.state()
        for number, body in enumerate(bodies, 1):
            with self.subTest(part=number):
                result = self.engine.view_index(**arguments)
                total = len(bodies)
                expected = (
                    f'<coglib:beliefs view="index" library="Acceptance" id="L-ACCEPTANCE" part="{number}/{total}">\n'
                    + body + "\n</coglib:beliefs>"
                )
                if number < total:
                    cursor = result["cursor"]
                    self.assertIsInstance(cursor, str)
                    key = "index_parts_more" if number + 1 < total else "index_part_more"
                    expected += "\n" + TEXTS[key].format(
                        next_part=number + 1, total_parts=total, cursor=cursor,
                    )
                    arguments = {"cursor": cursor}
                else:
                    self.assertIsNone(result["cursor"])
                self.assertEqual(render.render_tool_result("view_index", result), expected)
        self.assertEqual(self.state(), before)

    def test_diary_continuation_counts_utf8_bytes_including_its_heading(self):
        self.concept("A")
        self.write("start")
        prefix = TEXTS["index_diary_continued"] + "\n"
        size = 8192 - len(prefix.encode())
        line = "é" * (size // 2) + "x" * (size % 2)
        self.write(line)
        self.write("尾\r\n\n")
        self.assertEqual(len((prefix + line).encode()), 8192)
        diary_heading = TEXTS["index_diary_heading"]
        self.assert_index_parts([
            "\n\n".join((index_heading(1, 0),
                         TEXTS["index_goal_empty"], diary_heading + "\nstart")),
            prefix + line,
            prefix + "尾\r\n\n\n\n" + TEXTS["index_focus_empty"] + "\n\n## A — A\nunderstanding: topic A\n"
            + RENDER_TEXTS["no_beliefs"],
        ])

    def test_oversized_diary_units_stand_alone_and_absorb_notice_opens_next_part(self):
        self.engine = LibraryEngine(self.path, "L-ACCEPTANCE", trigger_bytes=1024, buffer_bytes=18432, fallback_bytes=512)
        first, second = "界" * 3000, "🙂" * 2200 + "\n"
        self.write(first)
        self.write(second)
        size = len((first + "\n" + second).encode())
        self.assert_index_parts([
            "# Cognitive library Acceptance\n\n" + TEXTS["index_goal_empty"],
            TEXTS["index_diary_heading"] + "\n" + first,
            TEXTS["index_diary_continued"] + "\n" + second,
            TEXTS["absorb_invitation"].format(size=f"{size / 1024:.1f} KB", limit="19.0 KB", fallback="0.5 KB") +
            "\n\n" + TEXTS["index_focus_empty"] +
            "\n\nThis library has no concepts yet. Create one with create_concept to start.",
        ])

    def test_concept_moves_whole_and_oversized_concept_splits_between_entries(self):
        self.concept("B")
        self.concept("A")
        line = "é" * 3600
        self.write(line)
        belief = "例" * 950 + "\n- inside the belief"
        entry_lines = []
        for number in range(1, 4):
            self.create(f"A-{number}", belief=belief)
            entry_lines.append(f"- A-{number} [medium]: {belief}")
        heading = index_heading(1, 1)
        diary = TEXTS["index_diary_heading"] + "\n" + line
        first = "\n\n".join((heading, TEXTS["index_goal_empty"], diary, TEXTS["index_focus_empty"]))
        folded = (
            "## Folded concepts (read with query_concept or search_entries)\n"
            "- B — B: topic B"
        )
        self.assert_index_parts([
            first, "\n".join(("## A — A", "understanding: topic A", *entry_lines[:2])),
            TEXTS["index_concept_continued"].format(concept_ip="A", name="A") + "\n" + entry_lines[2] + "\n\n" + folded,
        ], expanded_concepts=["A"])
        self.engine.write_entry("delete", "A-3")
        # Now the first entry would fit beside the diary, but the whole two-entry concept fits a fresh part.
        shorter_line = "é" * 2350
        self.edit(line, shorter_line)
        diary = TEXTS["index_diary_heading"] + "\n" + shorter_line
        first = "\n\n".join((heading, TEXTS["index_goal_empty"], diary, TEXTS["index_focus_empty"]))
        self.assert_index_parts([
            first, "\n".join(("## A — A", "understanding: topic A", *entry_lines[:2]))
            + "\n\n" + folded,
        ], expanded_concepts=["A"])

    def test_folded_heading_stays_with_first_line_and_subsequent_lines_are_whole(self):
        topic = "🙂" * 500
        for ip in "ABCDE":
            self.concept(ip, topic)
        line = "é" * 3700
        self.write(line)
        folded = [f"- {ip} — {ip}: {topic}" for ip in "EDCBA"]
        self.assert_index_parts([
            "\n\n".join((index_heading(0, 5),
                         TEXTS["index_goal_empty"],
                         TEXTS["index_diary_heading"] + "\n" + line, TEXTS["index_focus_empty"])),
            "\n".join(("## Folded concepts (read with query_concept or search_entries)", *folded[:4])),
            folded[4],
        ], expanded_concepts=[])

    def test_index_explicit_parts_read_one_snapshot_in_parallel_without_writes(self):
        part_bytes = 2048
        self.concept("A")
        self.create("A-1")
        self.write("\n".join(char * 1500 for char in "甲乙丙"))
        self.engine.seen_entry_ids = {"seen"}
        first = self.engine.view_index(["A"], part_bytes=part_bytes)
        self.assertEqual(self.engine.seen_entry_ids, set())
        self.engine.seen_entry_ids.add("seen")
        total, cursor = first["total_parts"], first["cursor"]
        self.assertGreaterEqual(total, 4)
        self.assertIsInstance(cursor, str)
        before = self.persisted_state()
        cursors = db_rows(self.path, "SELECT * FROM cursors")
        self.assertEqual(len(cursors), 1)

        def read(part):
            return self.engine.view_index(cursor=cursor, part=part, part_bytes=part_bytes)

        requested = [*range(total, 0, -1), 2, 1]
        with ThreadPoolExecutor(max_workers=4) as workers:
            explicit = list(workers.map(read, requested))
        self.assertEqual(db_rows(self.path, "SELECT * FROM cursors"), cursors)
        self.assertEqual(self.persisted_state(), before)
        self.assertEqual(self.engine.seen_entry_ids, {"seen"})

        sequential = [first]
        while next_cursor := sequential[-1]["cursor"]:
            sequential.append(self.engine.view_index(cursor=next_cursor, part_bytes=part_bytes))
        self.assertEqual(len(sequential), total)
        for number, page in zip(requested, explicit):
            with self.subTest(part=number):
                expected = sequential[number - 1]
                self.assertEqual(page, {**expected, "cursor": None})
                self.assertEqual(page["body"].encode("utf-8"), expected["body"].encode("utf-8"))
                text = render.render_tool_result("view_index", page)
                sequential_text = render.render_tool_result("view_index", expected)
                self.assertEqual(text, sequential_text.split("\n</coglib:beliefs>", 1)[0] + "\n</coglib:beliefs>")
        self.assertEqual(self.engine.view_index(cursor=sequential[1]["cursor"], part=1, part_bytes=part_bytes),
                         {**first, "cursor": None})

    def test_index_explicit_part_argument_validation(self):
        read = self.engine.view_index
        for arguments in ({"part": 2}, {"part": 2, "expanded_concepts": []}):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.assert_error("INVALID_ARGUMENT", read, **arguments),
                                 {"field": "arguments.part", "reason": REASONS["part_requires_cursor"]})
        for arguments in ({"cursor": "0123456789", "expanded_concepts": []},
                          {"cursor": "0123456789", "expanded_concepts": [], "part": 2}):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.assert_error("INVALID_ARGUMENT", read, **arguments),
                                 {"field": "arguments.cursor", "reason": REASONS["cursor_alone"]})
        for part in (0, -1, "2", True):
            reason = (REASONS["below_minimum"].format(minimum=1) if type(part) is int
                      else REASONS["expected_type"].format(expected="integer"))
            with self.subTest(part=part):
                self.assertEqual(self.assert_error("INVALID_ARGUMENT", read, cursor="0123456789", part=part),
                                 {"field": "arguments.part", "reason": reason})
        self.assertEqual(self.assert_error("INVALID_ARGUMENT", read, part=0),
                         {"field": "arguments.part", "reason": REASONS["below_minimum"].format(minimum=1)})
        for cursor in ("", " \t"):
            self.assert_error("INVALID_CURSOR", read, cursor=cursor, part=2)

    def test_index_explicit_part_checks_snapshot_before_bounds(self):
        part_bytes = 2048
        self.concept("A")
        self.create("A-1")
        self.create("A-2")
        self.write("\n".join(char * 1600 for char in "abc"))
        read = self.engine.view_index
        first = read(part_bytes=part_bytes)
        total, cursor = first["total_parts"], first["cursor"]
        self.assertEqual(self.assert_error("INVALID_ARGUMENT", read, cursor=cursor, part=total + 1,
                                           part_bytes=part_bytes),
                         {"field": "arguments.part", "reason": REASONS["part_out_of_range"].format(total=total)})
        self.assert_error("STALE_CURSOR", read, cursor=cursor, part=2, part_bytes=4096)
        search_cursor = self.engine.search_entries("original belief", limit=1)["cursor"]
        self.assertIsInstance(search_cursor, str)
        self.assert_error("STALE_CURSOR", read, cursor=search_cursor, part=2, part_bytes=part_bytes)
        for board, change in (
            ("diary", lambda: self.write("more")),
            ("focus", lambda: self.set_focus(["A"])),
            ("content", lambda: self.engine.write_entry("update", "A-1", explanation="updated")),
        ):
            with self.subTest(change=board):
                first = read(part_bytes=part_bytes)
                change()
                self.assert_error("STALE_CURSOR", read, cursor=first["cursor"], part=first["total_parts"] + 1,
                                  part_bytes=part_bytes)

    def test_index_cursor_validation_replay_and_staleness(self):
        self.engine = LibraryEngine(self.path, "L-ACCEPTANCE", trigger_bytes=16000, fallback_bytes=12000)
        self.concept("A")
        self.create("A-1")
        self.write("x")
        self.write("🙂" * 2500)
        before, audit = self.state(), self.engine.admin_log()
        full = self.engine.view_index([], part_bytes=32768)
        cursor = self.engine.view_index([])["cursor"]
        self.assertRegex(cursor, r"^[0123456789ABCDEFGHJKMNPQRSTVWXYZ]{10}\Z")
        self.assertEqual(cursor, self.engine.view_index([])["cursor"])
        second = self.engine.view_index(cursor=f"\t'{cursor.lower()}' ")
        self.assertEqual(second["body"], render.index_parts(full)[1])
        self.assertEqual(second["part"], 2)
        self.assertEqual(self.engine.view_index(cursor=cursor), self.engine.view_index(cursor=cursor))
        self.assertEqual((self.state(), self.engine.admin_log()), (before, audit))
        self.assert_error("INVALID_CURSOR", self.engine.view_index, cursor=cursor[:-3])
        self.assertEqual(self.assert_error("INVALID_ARGUMENT", self.engine.view_index, [], cursor),
                         {"field": "arguments.cursor", "reason": REASONS["cursor_alone"]})
        other_path = self.workspace / "other.db"
        store.backup_sqlite_db(self.path, other_path)
        with store.transaction(other_path, write=True) as db:
            store.set_meta(db, "library_id", "OTHER")
        self.assert_error("STALE_CURSOR", LibraryEngine(other_path, "OTHER").view_index, cursor=cursor)
        for change in (lambda: self.write("new"), lambda: self.edit("new", "new"),
                       lambda: self.engine.write_entry("update", "A-1", explanation="index text stays the same"),
                       lambda: self.engine.mutate("set_goal", {"text": "aim"}), self.close):
            cursor = self.engine.view_index()["cursor"]
            change()
            self.assert_error("STALE_CURSOR", self.engine.view_index, cursor=cursor)

    def test_close_rolls_back_archive_and_receipt_if_opening_the_new_page_fails(self):
        self.write("keep this")
        with store.transaction(self.path, write=True) as db:
            db.execute("""CREATE TRIGGER stop_close BEFORE INSERT ON diary_pages
                          BEGIN SELECT RAISE(ABORT, 'interrupted'); END""")
        before = self.persisted_state()
        self.assert_error("STORAGE_ERROR", self.close, request_id="close")
        self.assertEqual(self.persisted_state(), before)

    def test_changed_addresses_are_scoped_to_the_page_and_actual_entry_writes(self):
        self.concept("A")
        self.create("A-1")
        self.create("A-2")
        self.write("carry")
        self.close()
        self.engine.write_entry("update", "A-1", belief="original belief")
        self.engine.write_entry("update", "A-2", belief="new")
        self.engine.write_entry("update", "A-2", explanation="also new")
        self.engine.manage_concept("readdress", concept_ip="A", new_concept_ip="B")
        self.engine.write_entry("delete", "B-1")
        self.close()
        self.assertEqual(db_rows(self.path, "SELECT page, entry_ip FROM diary_page_changes ORDER BY page, entry_ip"),
                         [(1, "A-1"), (1, "A-2"), (2, "A-2"), (2, "B-1")])

    def test_board_receipts_replay_without_usage_changes_or_review_alerts(self):
        self.concept("A")
        self.concept("B")
        self.create("A-1")
        self.create("B-1", explanation="@A-1")
        self.engine.write_entry("update", "A-1", confidence="high")
        self.assertTrue(self.engine.list_reviews()["pending_reviews"])
        before = self.state()
        writes = [("write_diary", {"text": "@MISSING-7"}), ("edit_diary", {"old_text": "-7", "new_text": "-8"}),
                  ("close_diary", {}), ("set_goal", {"text": "@MISSING-1"})]
        receipts = []
        for name, args in writes:
            args["request_id"] = name
            receipt = self.engine.mutate(name, args)
            receipts.append(receipt)
            self.assertNotIn("pending_reviews_reminder", receipt)
            self.assertNotIn("<coglib:review_alert", render.render_tool_result(name, receipt))
        self.assertEqual(render.render_tool_result("set_goal", receipts[-1]), TEXTS["set_goal_receipt"])
        self.engine.mutate("set_goal", {"text": "second"})
        self.assert_error("INVALID_ARGUMENT", self.engine.mutate, "set_goal", {"text": "s" * 1001})
        self.assertEqual(db_rows(self.path, "SELECT id, text FROM goal"), [(1, "second")])
        self.assertEqual(self.engine.view_index()["goal"], "second")
        saved = self.persisted_state()
        for (name, args), receipt in zip(writes, receipts):
            self.assertEqual(self.engine.mutate(name, args), receipt)
        self.assert_error("IDEMPOTENCY_CONFLICT", self.write, "different", request_id="write_diary")
        self.assert_error("IDEMPOTENCY_CONFLICT", self.close, request_id="set_goal")
        self.assertEqual(self.engine.read_diary()["lines"], ["@MISSING-8"])
        self.assertEqual(self.persisted_state(), saved)
        self.assertEqual(self.state(), (before[0] | {"diary_revision": 3}, before[1]))

    def test_restore_keeps_the_snapshotted_boards_and_archives(self):
        self.concept("A")
        self.create("A-1")
        self.write("previous")
        self.close()
        self.edit("previous", "current")
        self.engine.mutate("set_goal", {"text": "goal"})
        self.set_focus(["A"])
        snapshot = self.workspace / "saved.db"
        store.backup_sqlite_db(self.path, snapshot)
        self.close()
        self.write("after snapshot")
        self.engine.mutate("set_goal", {"text": "later"})
        self.set_focus([])
        store.restore_library_db(self.path, snapshot)
        for table in ("diary_pages", "diary_log", "diary_page_changes", "goal", "focus"):
            self.assertEqual(db_rows(self.path, f"SELECT * FROM {table}"), db_rows(snapshot, f"SELECT * FROM {table}"))


class BoardDispatchTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.registry = Registry(self.workspace)
        self.library_id = self.registry.create_library("owner")["library_id"]
        self.service = self.start_service()

    def start_service(self):
        return daemon.WorkspaceDaemon(self.registry, self.temp / "run" / "unused.sock", Event())

    def test_view_index_dispatch_accepts_explicit_part(self):
        call = self.service.tool
        call("owner", "write_diary", {"text": "x" * 2200})
        first = call("owner", "view_index", {}, part_bytes=2048)
        reread = call("owner", "view_index", {"cursor": first["cursor"], "part": 1}, part_bytes=2048)
        self.assertIsInstance(first["cursor"], str)
        self.assertEqual(reread, {**first, "cursor": None})

    def test_all_board_tools_require_a_current_binding_including_retries(self):
        calls = [("read_diary", {}), ("write_diary", {"text": "hello", "request_id": "append"}),
                 ("edit_diary", {"old_text": "hello", "new_text": "hi"}), ("close_diary", {}),
                 ("set_goal", {"text": "aim"}), ("set_focus", {"concept_ips": [], "request_id": "clear"})]
        for name, args in calls:
            with self.subTest(tool=name):
                self.assert_error("BINDING_REQUIRED", self.service.tool, "unbound", name, args)
                self.service.tool("owner", name, args)
        self.service.session_last_bound_library["owner"] = self.library_id
        self.service.admin("admin_force_unbind", {"library_id": self.library_id})
        for name, args in calls:
            self.assert_error("SESSION_REBOUND", self.service.tool, "owner", name, args)

    def test_threshold_file_and_daemon_environment(self):
        defaults = {"trigger_bytes": 21504, "buffer_bytes": 7168, "fallback_bytes": 7168}
        values = {"trigger_bytes": 500, "buffer_bytes": 120, "fallback_bytes": 100}
        self.assertEqual(self.service.admin("admin_diary_thresholds", {}), defaults)
        self.assertEqual(self.service.admin("admin_diary_thresholds", values), values)
        self.assertEqual(json.loads(self.service.thresholds_path.read_bytes()), values)
        self.assertEqual(self.start_service().admin("admin_diary_thresholds", {}), values)
        with patch.dict(os.environ, {"COGLIB_DIARY_TRIGGER_BYTES": "300", "COGLIB_DIARY_BUFFER_BYTES": "10",
                                     "COGLIB_DIARY_FALLBACK_BYTES": "50"}):
            override = self.start_service()
            self.assertEqual(override.admin("admin_diary_thresholds", {}),
                             {"trigger_bytes": 300, "buffer_bytes": 10, "fallback_bytes": 50})
            override.tool("owner", "write_diary", {"text": "x" * 310})
            self.assert_error("DIARY_FULL", override.tool, "owner", "write_diary", {"text": "x"})
            self.assert_error("DIARY_NOT_ABSORBED", override.tool, "owner", "close_diary", {})
            override.tool("owner", "edit_diary", {"old_text": "x" * 310, "new_text": "x" * 50})
            override.tool("owner", "close_diary", {})
            self.assertEqual(override.tool("owner", "read_diary", {})["lines"], ["x" * 50])
        for invalid in ("0", "100", "invalid"):
            with patch.dict(os.environ, {"COGLIB_DIARY_TRIGGER_BYTES": invalid}), redirect_stderr(StringIO()) as err:
                self.assertEqual(self.start_service().admin("admin_diary_thresholds", {}), defaults)
                self.assertEqual(len(err.getvalue().splitlines()), 1)
        with patch.dict(os.environ, {"COGLIB_DIARY_BUFFER_BYTES": "250"}):
            self.assertEqual(self.start_service().admin("admin_diary_thresholds", {}), values | {"buffer_bytes": 250})
        self.assertEqual(json.loads(self.service.thresholds_path.read_bytes()), values)

    def test_cli_rejects_incomplete_or_invalid_thresholds(self):
        for options in (["--buffer-bytes", "1"], ["--trigger-bytes", "10", "--fallback-bytes", "3"],
                        ["--trigger-bytes", "10", "--buffer-bytes", "1", "--fallback-bytes", "10"],
                        ["--trigger-bytes", "10", "--buffer-bytes", "1", "--fallback-bytes", "0"],
                        ["--trigger-bytes", "10", "--buffer-bytes", "0", "--fallback-bytes", "1"],
                        ["--trigger-bytes", "10", "--buffer-bytes", "x", "--fallback-bytes", "1"]):
            with self.subTest(options=options), redirect_stdout(StringIO()) as output:
                code = admin_cli.main(["--workspace", str(self.workspace), "--json", "diary-thresholds", *options])
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(output.getvalue())["code"], "INVALID_ARGUMENT")
        self.assertFalse(self.service.thresholds_path.exists())

    def test_diary_log_keeps_session_and_exact_arguments_across_pages(self):
        call = self.service.tool
        args = {"text": "past\r\n", "request_id": "first"}
        call("owner", "write_diary", args)
        call("owner", "write_diary", {"text": "today"})
        call("owner", "edit_diary", {"old_text": "past\r\n", "new_text": ""})
        call("owner", "close_diary", {})
        call("owner", "write_diary", args)  # Replay from the closed page.
        self.assert_error("DIARY_TEXT_NOT_FOUND", call, "owner", "edit_diary", {"old_text": "past", "new_text": ""})
        call("owner", "edit_diary", {"old_text": "today", "new_text": "today"})
        rows = db_rows(self.registry.library_path(self.library_id),
                       "SELECT page, seq, tool, text, old_text, new_text, session_id, at FROM diary_log ORDER BY page, seq")
        self.assertEqual([r[:-1] for r in rows], [
            (1, 1, "write_diary", "past\r\n", None, None, "owner"),
            (1, 2, "write_diary", "today", None, None, "owner"),
            (1, 3, "edit_diary", None, "past\r\n", "", "owner"),
            (2, 1, "edit_diary", None, "today", "today", "owner"),
        ])
        for row in rows:
            self.assertIsNotNone(datetime.fromisoformat(row[-1]).utcoffset())
        self.assertNotIn("past", render.render_tool_result("view_index", call("owner", "view_index", {})))
