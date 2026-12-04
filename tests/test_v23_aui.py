"""Tests for coglib v2.3.0 AUI repairs: unlinked mentions, read-before-update/consolidate,
atomic consolidation, hub-relation nudge, concept name display dedup, and diary blank-line cleanup."""

import json
import os
import subprocess
import sys
from threading import Event
import socket

from coglib import contract, daemon, errors, render, store
from coglib.engine import LibraryEngine
from coglib.registry import Registry
from tests import ENTRY, ROOT, TIMEOUT, DaemonTestCase, IsolatedTestCase, db_rows


class V23EngineTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.registry = Registry(self.workspace)
        sock_dir = self.temp / "run"
        sock_dir.mkdir(exist_ok=True)
        self.service = daemon.WorkspaceDaemon(self.registry, sock_dir / "unused.sock", Event())
        self.owner = self._session()
        self.library_id = self.service.tool(self.owner, "bind_library", {"name": "V23"})["library_id"]
        self.path = self.registry.library_path(self.library_id)

    def _session(self):
        server, peer = socket.socketpair()
        self.addCleanup(server.close)
        self.addCleanup(peer.close)
        sid = self.service.open_session(server)
        self.addCleanup(self.service.close_session, sid)
        return sid

    def call(self, tool, args=None, *, session=None):
        return self.service.tool(session or self.owner, tool, args or {})

    def test_unlinked_bare_mentions_hint_and_filters(self):
        self.call("create_concept", {"concept_ip": "A", "name": "Alpha", "understanding": "u"})
        r1 = self.call("create_entry", {"entry_ip": "A-1", **ENTRY, "belief": "root claim"})
        self.assertNotIn("unlinked_mentions", r1)

        # Bare mention of live A-1 + non-existent ISO-9001 + self A-2
        r2 = self.call("create_entry", {
            "entry_ip": "A-2",
            "belief": "Extends A-1 under ISO-9001 and A-2 itself.",
            "confidence": "medium",
            "explanation": "Builds on A-1 again and NOPE-9.",
            "evidence_chain": "See A-1.",
        })
        self.assertEqual(r2["unlinked_mentions"], ["A-1"])
        rendered = render.render_tool_result("create_entry", r2)
        self.assertIn("unlinked mentions: A-1", rendered)
        self.assertIn("@A-1", rendered)

        # Once linked with @A-1 in one field, bare A-1 in another field is not flagged.
        r3 = self.call("update_entry", {
            "entry_ip": "A-2",
            "belief": "Extends @A-1 under ISO-9001.",
            "explanation": "Builds on A-1 again.",
        })
        self.assertNotIn("unlinked_mentions", r3)
        self.assertNotIn("missing_mentions", r3)
        self.assertEqual([ref["target_ip"] for ref in r3["references"]], ["A-1"])

    def test_missing_bare_mentions_hint_on_write_and_query(self):
        self.call("create_concept", {"concept_ip": "A", "name": "Alpha", "understanding": "u"})
        self.call("create_concept", {"concept_ip": "B", "name": "Beta", "understanding": "u"})
        self.call("create_entry", {"entry_ip": "A-1", **ENTRY, "belief": "root"})
        # Mention live A-1, missing A-9 (live concept A), and non-concept UTF-8 / NOPE-4.
        r1 = self.call("create_entry", {
            "entry_ip": "B-1",
            "belief": "Uses A-1 and stale A-9 with UTF-8.",
            "confidence": "medium",
            "explanation": "Also mentions NOPE-4 and B-7.",
            "evidence_chain": "See A-9.",
        })
        self.assertEqual(r1["unlinked_mentions"], ["A-1"])
        self.assertEqual(r1["missing_mentions"], ["A-9", "B-7"])
        rendered_write = render.render_tool_result("create_entry", r1)
        self.assertIn("mentions not matching any live entry: A-9, B-7", rendered_write)
        self.assertNotIn("UTF-8", rendered_write)
        self.assertNotIn("NOPE-4", rendered_write)

        # query_entry surfaces missing_mentions without adding unlinked_mentions noise.
        q1 = self.call("query_entry", {"entry_ip": "B-1"})
        self.assertEqual(q1["missing_mentions"], ["A-9", "B-7"])
        self.assertNotIn("unlinked_mentions", q1)
        rendered_query = render.render_tool_result("query_entry", q1)
        self.assertIn("mentions not matching any live entry: A-9, B-7", rendered_query)

        # Clean entry has no missing_mentions on query_entry.
        q_clean = self.call("query_entry", {"entry_ip": "A-1"})
        self.assertNotIn("missing_mentions", q_clean)

        # Consolidating entries does not flag the just-consolidated source IPs as missing.
        self.call("create_entry", {"entry_ip": "A-2", **ENTRY, "belief": "second"})
        rc = self.call("consolidate_entries", {
            "source_entry_ips": ["A-1", "A-2"],
            "entry_ip": "A-1",
            "belief": "combined",
            "confidence": "high",
            "explanation": "Subsumes A-2 and notes stale A-8.",
            "evidence_chain": "evidence",
        })
        self.assertEqual(rc["missing_mentions"], ["A-8"])
        self.assertNotIn("A-2", rc["missing_mentions"])

    def test_read_before_update_wall_resets_on_view_index_and_unlocks_on_query_entry(self):
        self.call("create_concept", {"concept_ip": "A", "name": "Alpha", "understanding": "u"})
        self.call("create_entry", {"entry_ip": "A-1", **ENTRY, "explanation": "original expl"})
        # Same context right after create_entry: allowed without query_entry.
        self.call("update_entry", {"entry_ip": "A-1", "explanation": "same-context expl"})

        # view_index (page 1) resets seen_entry_ids (new generation / compaction boundary).
        self.call("view_index", {})

        # Updating only belief or confidence still succeeds without query_entry.
        self.call("update_entry", {"entry_ip": "A-1", "belief": "sharper claim"})
        self.call("update_entry", {"entry_ip": "A-1", "confidence": "low"})

        # Updating explanation or evidence_chain is refused with READ_BEFORE_UPDATE.
        details = self.assert_error(
            "READ_BEFORE_UPDATE", self.call, "update_entry",
            {"entry_ip": "A-1", "explanation": "blind overwrite"},
        )
        self.assertEqual(details, {"entry_ip": "A-1"})
        self.assert_error(
            "READ_BEFORE_UPDATE", self.call, "update_entry",
            {"entry_ip": "A-1", "evidence_chain": "blind evidence"},
        )
        self.assertEqual(LibraryEngine(self.path, self.library_id).admin_entry("A-1")["explanation"],
                         "same-context expl")

        # Calling query_entry unlocks updating explanation and evidence_chain.
        self.call("query_entry", {"entry_ip": "A-1"})
        self.call("update_entry", {"entry_ip": "A-1", "explanation": "informed expl", "evidence_chain": "informed evid"})
        self.assertEqual(LibraryEngine(self.path, self.library_id).admin_entry("A-1")["explanation"], "informed expl")

        # Admin write bypasses session read gate.
        self.service.admin("admin_write", {
            "library_id": self.library_id, "action": "update", "entry_ip": "A-1", "explanation": "admin expl",
        })
        self.assertEqual(LibraryEngine(self.path, self.library_id).admin_entry("A-1")["explanation"], "admin expl")

        # Cross-session takeover starts with an empty seen set and enforces READ_BEFORE_UPDATE.
        new_owner = self._session()
        req = self.call("bind_library", {"library_id": self.library_id}, session=new_owner)["request_id"]
        self.service.admin("admin_approve_request", {"request_id": req})
        self.assert_error(
            "READ_BEFORE_UPDATE", self.call, "update_entry",
            {"entry_ip": "A-1", "explanation": "new session blind"}, session=new_owner,
        )
        self.call("query_entry", {"entry_ip": "A-1"}, session=new_owner)
        self.call("update_entry", {"entry_ip": "A-1", "explanation": "new session informed"}, session=new_owner)
        self.assertEqual(LibraryEngine(self.path, self.library_id).admin_entry("A-1")["explanation"],
                         "new session informed")

    def test_ack_review_requires_reading_in_current_context_and_audits_trimmed_reason(self):
        self.call("create_concept", {"concept_ip": "A", "name": "Alpha", "understanding": "u"})
        self.call("create_entry", {"entry_ip": "A-1", **ENTRY})
        self.call("create_entry", {"entry_ip": "A-2", **ENTRY, "explanation": "Depends on @A-1."})
        args = {"entry_ip": "A-2", "target_ip": "A-1", "reason": "  The dependent inference still holds.\n"}
        self.call("update_entry", {"entry_ip": "A-1", "belief": "Revised wording"})
        self.assertEqual(self.call("ack_review", args)["reason"], args["reason"].strip())

        self.call("update_entry", {"entry_ip": "A-1", "belief": "Narrower premise"})
        self.call("view_index")
        pending = self.call("list_reviews")
        self.assertEqual(len(pending["pending_reviews"]), 1)
        for validation_args in ({}, {"reason": " \t\n"}, {"reason": "理" * 501}):
            self.assert_error("INVALID_ARGUMENT", self.call, "ack_review", {"entry_ip": "A-2"} | validation_args)
        self.assert_error("ENTRY_NOT_FOUND", self.call, "ack_review", args | {"entry_ip": "A-3"})
        self.assert_error("REVIEW_NOT_FOUND", self.call, "ack_review", args | {"target_ip": "A-3"})
        self.assert_error("REVIEW_NOT_FOUND", self.call, "ack_review", args | {"entry_ip": "A-1"})
        self.assertEqual(self.assert_error("READ_BEFORE_ACK", self.call, "ack_review", args), {"entry_ip": "A-2"})
        self.assert_error("READ_BEFORE_ACK", self.call, "ack_review", {"entry_ip": "A-2", "reason": args["reason"]})
        self.assertEqual(self.call("list_reviews"), pending)

        self.call("query_entry", {"entry_ip": "A-2"})
        receipt = self.call("ack_review", args)
        reason = args["reason"].strip()
        self.assertEqual(receipt["reason"], reason)
        self.assertEqual(render.render_tool_result("ack_review", receipt).splitlines()[1],
                         contract.RENDER_TEXTS["review_reaffirmed"].format(reason=reason))
        self.assertEqual(self.call("list_reviews"), {"pending_reviews": []})
        rows = db_rows(self.path, "SELECT summary_json FROM audit_log WHERE tool = 'ack_review'")
        self.assertEqual([json.loads(summary)["reason"] for summary, in rows], [reason, reason])

        self.call("delete_entry", {"entry_ip": "A-1"})
        self.call("view_index")
        self.assert_error("CANNOT_ACK_BLACK_LINK", self.call, "ack_review", args)
        self.assert_error("REVIEW_NOT_FOUND", self.call, "ack_review", {"entry_ip": "A-2", "reason": reason})
        self.assertEqual(self.call("list_reviews")["pending_reviews"][0]["level"], "black")

    def test_consolidate_entries_at_full_capacity_migrates_refs_with_grey_review(self):
        self.call("create_concept", {"concept_ip": "A", "name": "Alpha", "understanding": "u"})
        self.call("create_concept", {"concept_ip": "B", "name": "Beta", "understanding": "u"})
        for i in range(1, 11):
            self.call("create_entry", {"entry_ip": f"A-{i}", **ENTRY, "belief": f"claim {i}"})
        # Downstream B-1 cites both @A-1 (once) and @A-2 (twice in same field) and @A-1 in belief.
        self.call("create_entry", {
            "entry_ip": "B-1",
            "belief": "Depends on @A-1.",
            "confidence": "medium",
            "explanation": "Uses @A-1 plus @A-2 and again @A-2.",
            "evidence_chain": "Anchored in @A-3.",
        })
        # Concept A is full (10/10): create_entry fails with CONCEPT_FULL naming consolidate_entries.
        err = self.assert_error("CONCEPT_FULL", self.call, "create_entry", {"entry_ip": "A-11", **ENTRY})
        self.assertEqual(err, {"concept_ip": "A"})

        # After view_index, consolidate_entries requires reading unread sources first.
        self.call("view_index", {})
        self.call("query_entry", {"entry_ip": "A-1"})
        details = self.assert_error("READ_BEFORE_CONSOLIDATE", self.call, "consolidate_entries", {
            "source_entry_ips": ["A-1", "A-2", "A-3"],
            "entry_ip": "A-11",
            **ENTRY, "belief": "Deeper claim holding 1-3",
        })
        self.assertEqual(details, {"entry_ips": "A-2, A-3"})

        self.call("query_entry", {"entry_ip": "A-2"})
        self.call("query_entry", {"entry_ip": "A-3"})
        receipt = self.call("consolidate_entries", {
            "source_entry_ips": ["A-1", "A-2", "A-3"],
            "entry_ip": "A-11",
            "belief": "Deeper claim holding 1-3",
            "confidence": "high",
            "explanation": "Synthesizes 1, 2, 3.",
            "evidence_chain": "All three original sources.",
            "request_id": "cons-1",
        })
        self.assertEqual(receipt["consolidated_entry_ips"], ["A-1", "A-2", "A-3"])
        self.assertEqual(receipt["entry_ip"], "A-11")
        self.assertTrue(receipt.get("auto_rewritten_references"))
        rendered = render.render_tool_result("consolidate_entries", receipt)
        self.assertIn("consolidated: A-1, A-2, A-3 -> A-11", rendered)
        self.assertIn("@A-1 -> @A-11", rendered)
        self.assertIn("<coglib:review_alert black=\"0\" grey=\"1\">", rendered)
        self.assertIn("Deeper claim holding 1-3", rendered)
        self.assertIn("Anchored in @A-11.", rendered)

        # Downstream B-1 prose rewritten cleanly, occurrences aggregated (1 + 2 = 3 in explanation), grey review set.
        b1 = self.call("query_entry", {"entry_ip": "B-1"})
        self.assertEqual(b1["belief"], "Depends on @A-11.")
        self.assertEqual(b1["explanation"], "Uses @A-11 plus @A-11 and again @A-11.")
        self.assertEqual(b1["evidence_chain"], "Anchored in @A-11.")
        out = {(r["field"], r["target_ip"]): (r["occurrences"], r["status"]) for r in b1["outbound_references"]}
        self.assertEqual(out, {
            ("belief", "A-11"): (1, "live"),
            ("explanation", "A-11"): (3, "live"),
            ("evidence_chain", "A-11"): (1, "live"),
        })
        reviews = self.call("list_reviews", {})["pending_reviews"]
        self.assertEqual(len(reviews), 1)
        self.assertEqual((reviews[0]["entry_ip"], reviews[0]["target_ip"], reviews[0]["level"]),
                         ("B-1", "A-11", "grey"))

        # Source entries were removed and replay returns the stored receipt with fresh compact reminders.
        self.assert_error("ENTRY_NOT_FOUND", self.call, "query_entry", {"entry_ip": "A-1"})
        self.assertEqual(self.call("consolidate_entries", {
            "source_entry_ips": ["A-1", "A-2", "A-3"],
            "entry_ip": "A-11",
            "belief": "Deeper claim holding 1-3",
            "confidence": "high",
            "explanation": "Synthesizes 1, 2, 3.",
            "evidence_chain": "All three original sources.",
            "request_id": "cons-1",
        }), receipt | {"pending_reviews_reminder": b1["pending_reviews"]})
        self.call("create_entry", {"entry_ip": "A-12", **ENTRY, "belief": "now fits"})

    def test_consolidate_reusing_source_address_and_validation_guards(self):
        self.call("create_concept", {"concept_ip": "A", "name": "Alpha", "understanding": "u"})
        self.call("create_concept", {"concept_ip": "B", "name": "Beta", "understanding": "u"})
        self.call("create_entry", {"entry_ip": "A-1", **ENTRY, "belief": "first"})
        self.call("create_entry", {"entry_ip": "A-2", **ENTRY, "belief": "second @A-1"})
        self.call("create_entry", {"entry_ip": "A-3", **ENTRY, "belief": "third"})
        self.call("create_entry", {"entry_ip": "B-1", **ENTRY, "belief": "cites @A-1 and @A-2"})

        # Cross-concept sources rejected
        self.assert_error("INVALID_ARGUMENT", self.call, "consolidate_entries", {
            "source_entry_ips": ["A-1", "B-1"], "entry_ip": "A-4", **ENTRY,
        })
        # Target in wrong concept rejected
        self.assert_error("INVALID_ARGUMENT", self.call, "consolidate_entries", {
            "source_entry_ips": ["A-1", "A-2"], "entry_ip": "B-2", **ENTRY,
        })
        # Occupied non-source target rejected
        self.assert_error("ADDRESS_OCCUPIED", self.call, "consolidate_entries", {
            "source_entry_ips": ["A-1", "A-2"], "entry_ip": "A-3", **ENTRY,
        })
        # Self-reference to any subsumed source rejected
        self.assert_error("SELF_REFERENCE", self.call, "consolidate_entries", {
            "source_entry_ips": ["A-1", "A-2"], "entry_ip": "A-1", **ENTRY, "belief": "based on @A-2",
        })

        # Reuse A-1 cleanly
        receipt = self.call("consolidate_entries", {
            "source_entry_ips": ["A-1", "A-2"],
            "entry_ip": "A-1",
            **ENTRY, "belief": "unified A-1",
        })
        self.assertEqual(receipt["entry_ip"], "A-1")
        b1 = self.call("query_entry", {"entry_ip": "B-1"})
        self.assertEqual(b1["belief"], "cites @A-1 and @A-1")
        self.assertEqual(b1["outbound_references"][0]["occurrences"], 2)

    def test_hub_relation_nudge_fires_at_threshold_without_count(self):
        self.call("create_concept", {"concept_ip": "HUB", "name": "Hub", "understanding": "u"})
        for idx, ip in enumerate(("AA", "AB", "AC", "AD", "AE", "AF", "AG", "AH"), start=1):
            self.call("create_concept", {"concept_ip": ip, "name": ip, "understanding": "u"})
            receipt = self.call("relate_concepts", {"concept_ip": "HUB", "other_concept_ip": ip})
            rendered = render.render_tool_result("relate_concepts", receipt)
            if idx < 8:
                self.assertNotIn("many concepts", rendered)
            else:
                self.assertIn("HUB is now related to many concepts", rendered)
                self.assertIn("unrelate_concepts", rendered)

    def test_concept_display_name_dedups_leading_ip_prefix(self):
        self.call("create_concept", {"concept_ip": "COGLIB", "name": "COGLIB — 我住的库", "understanding": "u"})
        self.call("create_concept", {"concept_ip": "OTHER", "name": "Normal", "understanding": "u"})
        self.call("relate_concepts", {"concept_ip": "COGLIB", "other_concept_ip": "OTHER"})
        view = render.render_tool_result("query_concept", self.call("query_concept", {"concept_ip": "COGLIB"}))
        self.assertIn("## COGLIB — 我住的库", view)
        self.assertNotIn("COGLIB — COGLIB", view)
        other_view = render.render_tool_result("query_concept", self.call("query_concept", {"concept_ip": "OTHER"}))
        self.assertIn("COGLIB (我住的库)", other_view)

    def test_edit_diary_and_close_diary_clean_orphan_blank_lines(self):
        self.call("write_diary", {"text": "line one"})
        self.call("write_diary", {"text": "line two"})
        self.call("write_diary", {"text": "line three"})
        # Drop top line -> no leading blank line
        self.call("edit_diary", {"old_text": "line one", "new_text": ""})
        self.assertEqual(self.call("read_diary", {})["lines"], ["line two", "line three"])
        # Drop bottom line -> no dangling newline
        self.call("edit_diary", {"old_text": "line three", "new_text": ""})
        self.assertEqual(self.call("read_diary", {})["lines"], ["line two"])
        # Legacy leading blank lines stripped on close_diary carry-over
        self.call("edit_diary", {"old_text": "line two", "new_text": "\n\n\nline two"})
        self.call("close_diary", {})
        self.assertEqual(self.call("read_diary", {})["lines"], ["line two"])


class V23ZhLocaleSmokeTest(IsolatedTestCase):
    def test_zh_renders_all_v23_messages_cleanly(self):
        script = """
import tempfile
from pathlib import Path
from threading import Event
import socket
from coglib import daemon, render
from coglib.registry import Registry

with tempfile.TemporaryDirectory() as td:
    ws = Path(td)
    reg = Registry(ws)
    svc = daemon.WorkspaceDaemon(reg, ws / "unused.sock", Event())
    s1, s2 = socket.socketpair()
    sid = svc.open_session(s1)
    try:
        svc.tool(sid, "bind_library", {"name": "测试"})
        svc.tool(sid, "create_concept", {"concept_ip": "A", "name": "A — 甲", "understanding": "理解"})
        svc.tool(sid, "create_entry", {"entry_ip": "A-1", "belief": "一", "confidence": "low", "explanation": "解一", "evidence_chain": "证一"})
        r2 = svc.tool(sid, "create_entry", {"entry_ip": "A-2", "belief": "基于 A-1 与旧号 A-9（UTF-8）", "confidence": "medium", "explanation": "解二", "evidence_chain": "证二"})
        t2 = render.render_tool_result("create_entry", r2)
        assert "未建立依赖的提及：A-1" in t2 and "@A-1" in t2, t2
        assert "提及了不存在的条目地址：A-9" in t2 and "UTF-8" not in t2, t2
        q2 = svc.tool(sid, "query_entry", {"entry_ip": "A-2"})
        tq2 = render.render_tool_result("query_entry", q2)
        assert "提及了不存在的条目地址：A-9" in tq2, tq2
        svc.tool(sid, "view_index", {})
        try:
            svc.tool(sid, "update_entry", {"entry_ip": "A-1", "explanation": "盲改"})
            raise AssertionError("expected READ_BEFORE_UPDATE")
        except Exception as e:
            err_txt = render.render_tool_result("update_entry", e.to_payload(), is_error=True)
            assert "READ_BEFORE_UPDATE" in err_txt and "query_entry" in err_txt, err_txt
        svc.tool(sid, "query_entry", {"entry_ip": "A-1"})
        svc.tool(sid, "query_entry", {"entry_ip": "A-2"})
        rc = svc.tool(sid, "consolidate_entries", {
            "source_entry_ips": ["A-1", "A-2"], "entry_ip": "A-3",
            "belief": "深化", "confidence": "high", "explanation": "合解", "evidence_chain": "合证",
        })
        tc = render.render_tool_result("consolidate_entries", rc)
        assert "已深化合并：A-1, A-2 -> A-3" in tc, tc
        assert "A — A" not in tc, tc
        print("ZH_V23_OK")
    finally:
        svc.close_session(sid)
        s1.close(); s2.close()
"""
        env = {**os.environ, "COGLIB_LOCALE": "zh"}
        proc = subprocess.run([sys.executable, "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ZH_V23_OK", proc.stdout)
