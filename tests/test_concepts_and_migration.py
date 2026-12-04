"""Acceptance for v2.0.0: concepts, related-concept links, focal views, migration and the text channel."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
from threading import Event

from coglib import contract, daemon, render, store
from coglib.engine import LibraryEngine
from coglib.registry import Registry
from tests import (
    ADMIN, CONTRACT, ENTRY, PROCESS_TIMEOUT, ROOT, DaemonTestCase, EngineTestCase, IsolatedTestCase,
    db_rows, downgrade_to_v1, downgrade_to_v2,
)


def related_ips(view):
    return [concept["concept_ip"] for concept in view["related_concepts"]]


class RelatedConceptTests(EngineTestCase):
    def setUp(self):
        super().setUp()
        self.concept("FRUIT", name="Fruit")
        for number in range(1, 7):
            self.create(f"FRUIT-{number}")

    def differentiate(self, new_ip, *entry_ips, source="FRUIT", **extra):
        return self.engine.manage_concept(
            "differentiate", concept_ip=source, new_concept_ip=new_ip, name=extra.pop("name", new_ip.title()),
            understanding=f"understanding of {new_ip}", entry_ips=list(entry_ips), **extra,
        )

    def test_concept_receipt_subject_survives_idempotent_replay(self):
        args = {"concept_ip": "REPLAY", "name": "Replay", "understanding": "Replay subject",
                "request_id": "concept-subject-replay"}
        first = self.engine.mutate("create_concept", args)
        replay = self.engine.mutate("create_concept", args)
        self.assertEqual(first, replay)
        self.assertEqual(first["concept_ip"], "REPLAY")
        self.assertTrue(render.render_tool_result("create_concept", first).startswith(
            "create_concept REPLAY done (revision r" + str(first["revision"]) + ")"))
        self.assertEqual(render.render_tool_result("create_concept", replay),
                         render.render_tool_result("create_concept", first))

    def test_differentiate_links_origin_and_new_concept_without_linking_siblings(self):
        receipt = self.differentiate("CITRUS", "FRUIT-3", "FRUIT-4")
        self.assertEqual(receipt["concepts"], [
            {"concept_ip": "FRUIT", "name": "Fruit", "entry_count": 4,
             "related_concepts": [{"concept_ip": "CITRUS", "name": "Citrus"}]},
            {"concept_ip": "CITRUS", "name": "Citrus", "entry_count": 2,
             "related_concepts": [{"concept_ip": "FRUIT", "name": "Fruit"}]},
        ])
        self.assertEqual(receipt["hints"], [CONTRACT["receipt_hints"]["differentiate"].format(
            new_concept_ip="CITRUS", concept_ip="FRUIT")])
        self.differentiate("BERRY", "FRUIT-5")
        self.assertEqual(related_ips(self.engine.query_concept("FRUIT")), ["BERRY", "CITRUS"])
        self.assertEqual(related_ips(self.engine.query_concept("CITRUS")), ["FRUIT"])
        self.assertEqual(related_ips(self.engine.query_concept("BERRY")), ["FRUIT"])
        # Not transitive: a grandchild links only to its own origin.
        self.differentiate("LEMON", "CITRUS-3", source="CITRUS")
        self.assertEqual(related_ips(self.engine.query_concept("LEMON")), ["CITRUS"])
        self.assertEqual(related_ips(self.engine.query_concept("FRUIT")), ["BERRY", "CITRUS"])
        rows = db_rows(self.path, "SELECT created_revision FROM concept_relations ORDER BY created_revision")
        self.assertEqual(len(rows), 3)

    def test_merge_transfers_links_drops_self_loops_and_collapses_duplicates(self):
        self.differentiate("CITRUS", "FRUIT-3")
        self.differentiate("BERRY", "FRUIT-4")
        self.differentiate("LEMON", "CITRUS-3", source="CITRUS")
        # CITRUS (linked to FRUIT and LEMON) merges into LEMON: the CITRUS-LEMON link would be a self-loop.
        receipt = self.engine.manage_concept("merge", concept_ip="CITRUS", target_concept_ip="LEMON")
        self.assertEqual(receipt["concepts"], [
            {"concept_ip": "LEMON", "name": "Lemon", "entry_count": 1,
             "related_concepts": [{"concept_ip": "FRUIT", "name": "Fruit"}]},
        ])
        self.assertEqual(receipt["hints"], [CONTRACT["receipt_hints"]["merge"].format(
            concept_ip="CITRUS", target_concept_ip="LEMON")])
        self.assertEqual(related_ips(self.engine.query_concept("FRUIT")), ["BERRY", "LEMON"])
        # BERRY (linked to FRUIT) merges into FRUIT's other neighbour LEMON: the FRUIT link collapses into one.
        self.engine.manage_concept("merge", concept_ip="BERRY", target_concept_ip="LEMON")
        self.assertEqual(related_ips(self.engine.query_concept("LEMON")), ["FRUIT"])
        self.assertEqual(db_rows(self.path, "SELECT COUNT(*) FROM concept_relations"), [(1,)])

    def test_delete_removes_links_and_reports_lost_concepts_without_reviews(self):
        self.differentiate("CITRUS", "FRUIT-3")
        self.differentiate("BERRY", "FRUIT-4")
        receipt = self.engine.manage_concept("delete", concept_ip="FRUIT", cascade=True)
        self.assertEqual(receipt["lost_related_concepts"], [
            {"concept_ip": "BERRY", "name": "Berry"}, {"concept_ip": "CITRUS", "name": "Citrus"},
        ])
        self.assertNotIn("concepts", receipt)
        self.assertEqual(related_ips(self.engine.query_concept("CITRUS")), [])
        self.assertEqual(self.engine.view_index()["pending_reviews"], [])
        self.assertEqual(db_rows(self.path, "SELECT COUNT(*) FROM concept_relations"), [(0,)])

    def test_readdress_update_and_move_keep_links(self):
        self.differentiate("CITRUS", "FRUIT-3")
        self.engine.manage_concept("readdress", concept_ip="FRUIT", new_concept_ip="PRODUCE")
        self.engine.manage_concept("update", concept_ip="PRODUCE", name="Produce", understanding="All produce.")
        moved = self.engine.manage_concept("move_entry", entry_ip="PRODUCE-1", target_concept_ip="CITRUS")
        self.assertEqual(moved["concepts"], [{"concept_ip": "CITRUS", "name": "Citrus",
                                              "entry_count": 2,
                                              "related_concepts": [{"concept_ip": "PRODUCE", "name": "Produce"}]}])
        self.assertEqual(related_ips(self.engine.query_concept("PRODUCE")), ["CITRUS"])

    def test_every_tool_result_shows_the_focal_concepts_related_concepts(self):
        self.differentiate("CITRUS", "FRUIT-3")
        link = [{"concept_ip": "CITRUS", "name": "Citrus"}]
        focal = [{"concept_ip": "FRUIT", "name": "Fruit", "related_concepts": link}]
        self.assertEqual(self.engine.query_entry("FRUIT-1")["concepts"], focal)
        self.assertEqual(self.create("FRUIT-9")["concepts"], [focal[0] | {"entry_count": 6}])
        self.assertEqual(self.engine.write_entry("update", "FRUIT-9", belief="changed")["concepts"],
                         [focal[0] | {"entry_count": 6}])
        self.assertEqual(self.engine.write_entry("delete", "FRUIT-9")["concepts"], [focal[0] | {"entry_count": 5}])
        self.engine.write_entry("update", "FRUIT-1", explanation="@CITRUS-3")
        self.engine.write_entry("update", "CITRUS-3", belief="revised upstream")
        self.assertNotIn("concepts", self.engine.write_entry("ack_review", "FRUIT-1", reason="Premise still fits."))
        search = self.engine.search_entries("original explanation", limit=50)
        self.assertEqual([concept["concept_ip"] for concept in search["concepts"]], ["CITRUS", "FRUIT"])
        self.assertEqual(search["concepts"][1], focal[0])
        index = self.engine.view_index()
        self.assertEqual({row["concept_ip"]: row["related_concepts"] for row in index["concepts"]},
                         {"FRUIT": link, "CITRUS": [{"concept_ip": "FRUIT", "name": "Fruit"}]})
        folded = self.engine.view_index([])["concepts"]
        self.assertTrue(all("related_concepts" not in row for row in folded))

    def test_concept_names_are_free_text_and_duplicates_are_only_hinted(self):
        receipt = self.engine.manage_concept("create", concept_ip="APPLE", name="Fruit", understanding="Apples.")
        self.assertEqual(receipt["duplicate_name_concept_ips"], ["FRUIT"])
        self.assertEqual(receipt["hints"], [CONTRACT["receipt_hints"]["duplicate_concept_name"]])
        renamed = self.engine.manage_concept("update", concept_ip="APPLE", name="苹果 🍎")
        self.assertNotIn("duplicate_name_concept_ips", renamed)
        self.assertEqual(self.engine.query_concept("APPLE")["name"], "苹果 🍎")
        self.assertEqual(self.engine.search_entries("🍎")["results"], [])
        before = self.persisted_state()
        noop = self.engine.manage_concept("update", concept_ip="APPLE", name="苹果 🍎", understanding="Apples.")
        self.assertEqual(self.persisted_state(), before)
        self.assertEqual(noop["concepts"], [
            {"concept_ip": "APPLE", "name": "苹果 🍎", "entry_count": 0, "related_concepts": []},
        ])

    def test_failed_differentiate_leaves_no_link(self):
        self.concept("OTHER")
        before = self.persisted_state()
        self.assert_error("INVALID_RELOCATION", self.differentiate, "FRUIT", "FRUIT-1")
        self.assert_error("CONCEPT_EXISTS", self.differentiate, "OTHER", "FRUIT-1")
        self.assert_error("ENTRY_NOT_FOUND", self.differentiate, "CITRUS", "FRUIT-9")
        self.assertEqual(self.persisted_state(), before)


class MigrationTests(IsolatedTestCase):
    def test_pre_focus_library_and_snapshot_keep_boards_and_open_with_empty_focus(self):
        registry = Registry(self.workspace)
        library_id = registry.create_library("owner")["library_id"]
        path = registry.library_path(library_id)
        engine = LibraryEngine(path, library_id)
        engine.mutate("create_concept", {"concept_ip": "A", "name": "Alpha", "understanding": "Topic"})
        engine.mutate("set_goal", {"text": "goal"})
        engine.mutate("write_diary", {"text": "page"})
        expected = engine.view_index()
        with store.transaction(path, write=True) as db:
            db.execute("DROP TABLE focus")
            db.execute("DELETE FROM meta WHERE key = 'focus_revision'")
            generation = store.metadata(db)["content_generation"]

        registry.reconcile_on_startup()
        backup, = registry.snapshots_dir.iterdir()
        self.assertEqual(db_rows(path, "SELECT value FROM meta WHERE key = 'content_generation'"), [(str(generation),)])
        index = engine.view_index()
        self.assertEqual(index, expected)
        self.assertIn(CONTRACT["board_texts"]["index_focus_empty"], render.render_tool_result("view_index", index))
        engine.mutate("set_focus", {"concept_ips": ["A"]})
        store.restore_library_db(path, backup)
        self.assertEqual(engine.view_index(), expected)

    def test_pre_cursor_2_2_library_and_snapshots(self):
        registry = Registry(self.workspace)
        library_id = registry.create_library("owner")["library_id"]
        path = registry.library_path(library_id)
        engine = LibraryEngine(path, library_id)
        engine.mutate("write_diary", {"text": "a" * 3000})
        with store.transaction(path, write=True) as db:
            db.execute("DROP TABLE cursors")
        registry.reconcile_on_startup()
        old_backup, = registry.snapshots_dir.iterdir()
        self.assertEqual(store.library_schema_version(path), "2.2.0")
        token = engine.view_index(part_bytes=2048)["cursor"]
        self.assertIsNotNone(token)
        registry.reconcile_on_startup()
        self.assertEqual(list(registry.snapshots_dir.iterdir()), [old_backup])
        part = engine.view_index(cursor=token, part_bytes=2048)
        self.assertEqual(part["part"], 2)

        snapshot = store.backup_sqlite_db(path, self.workspace / "paged.db")
        self.assertEqual(LibraryEngine(snapshot, library_id).view_index(cursor=token, part_bytes=2048), part)
        store.restore_library_db(path, old_backup)
        self.assert_error("INVALID_CURSOR", engine.view_index, cursor=token, part_bytes=2048)
        self.assertIsNotNone(engine.view_index(part_bytes=2048)["cursor"])
        store.restore_library_db(path, snapshot)
        self.assert_error("STALE_CURSOR", engine.view_index, cursor=token, part_bytes=2048)

    def test_pre_board_v2_migration_backup_can_be_restored_with_a_fresh_page(self):
        for version in ("2.0.0", "2.1.0", "2.1.1"):
            with self.subTest(version=version):
                registry = Registry(self.workspace / version)
                library_id = registry.create_library("owner")["library_id"]
                path = registry.library_path(library_id)
                engine = LibraryEngine(path, library_id)
                engine.manage_concept("create", concept_ip="A", name="Alpha", understanding="Topic")
                with closing(sqlite3.connect(path)) as db, db:
                    downgrade_to_v2(db, version)
                registry.reconcile_on_startup()
                backup, = registry.snapshots_dir.iterdir()
                self.assertEqual(store.library_schema_version(backup), version)
                self.assertEqual(db_rows(backup, "SELECT name FROM sqlite_schema WHERE name = 'diary_pages'"), [])
                self.assertEqual(engine.admin_log(1)[0]["summary"], {
                    "from": version, "to": "2.2.0", "backup": str(backup),
                })
                self.assertEqual(db_rows(path, "SELECT page, text, closed_at FROM diary_pages"), [(1, "", None)])
                engine.mutate("write_diary", {"text": "after migration"})
                self.assertEqual(db_rows(path, "SELECT page, seq, text FROM diary_log"), [(1, 1, "after migration")])
                engine.mutate("set_goal", {"text": "new goal"})
                store.restore_library_db(path, backup)
                self.assertEqual(store.library_schema_version(path), "2.2.0")
                self.assertEqual(db_rows(path, "SELECT page, text, closed_at FROM diary_pages"), [(1, "", None)])
                self.assertEqual(db_rows(path, "SELECT * FROM diary_log"), [])
                self.assertEqual(db_rows(path, "SELECT * FROM goal"), [])
                self.assertEqual(engine.view_index()["concepts"][0]["concept_ip"], "A")

    def test_startup_opens_v2_2_library_without_changes_or_backups(self):
        registry = Registry(self.workspace)
        library_id = registry.create_library("owner")["library_id"]
        path = registry.library_path(library_id)
        engine = LibraryEngine(path, library_id)
        engine.mutate("create_concept", {"concept_ip": "A", "name": "Alpha", "understanding": "Topic"})
        engine.mutate("create_entry", {"entry_ip": "A-1", **ENTRY})
        self.assertEqual(store.library_schema_version(path), "2.2.0")
        before = path.read_bytes()
        Registry(self.workspace).reconcile_on_startup()
        self.assertEqual(engine.view_index()["concepts"][0]["entries"][0]["belief"], ENTRY["belief"])
        self.assertEqual(store.library_schema_version(path), "2.2.0")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(registry.snapshots_dir.iterdir()), [])

    def build_v1_library(self, version="1.0.1"):
        path = self.workspace / "L-OLD.db"
        store.init_library_db(path, "L-OLD", "旧主体")
        engine = LibraryEngine(path, "L-OLD")
        engine.manage_concept("create", concept_ip="A", name="ignored", understanding="旧主题")
        engine.write_entry("create", "A-1", **(ENTRY | {"confidence": "high"}))
        engine.write_entry("create", "A-2", **(ENTRY | {"confidence": "low", "explanation": "@A-1"}))
        downgrade_to_v1(path, version)
        return path

    def test_v1_libraries_migrate_once_with_backup_and_audit(self):
        for version in ("1.0.1", "1.1.0", "1.2.0"):
            with self.subTest(version=version):
                path = self.build_v1_library(version)
                generation = int(db_rows(path, "SELECT value FROM meta WHERE key = 'content_generation'")[0][0])
                backup = self.workspace / f"backup-{version}.db"
                summary = store.migrate_library_db(path, backup)
                self.assertEqual(summary, {"from": version, "to": "2.2.0", "backup": str(backup)})
                self.assertEqual(db_rows(backup, "SELECT value FROM meta WHERE key = 'schema_version'"), [(version,)])
                engine = LibraryEngine(path, "L-OLD")
                concept = engine.query_concept("A")
                self.assertEqual((concept["name"], concept["understanding"]), ("A", "旧主题"))
                self.assertEqual([entry["confidence"] for entry in concept["entries"]], ["high", "low"])
                self.assertEqual(engine.query_entry("A-2")["outbound_references"][0]["target_ip"], "A-1")
                meta = dict(db_rows(path, "SELECT key, value FROM meta"))
                self.assertEqual((meta["schema_version"], int(meta["content_generation"])), ("2.2.0", generation + 1))
                self.assertEqual(engine.admin_log(1)[0]["action"], "schema_migration")
                self.assertIsNone(store.migrate_library_db(path, self.workspace / "unused.db"))
                self.assertFalse((self.workspace / "unused.db").exists())
                path.unlink()

    def test_unknown_schema_versions_are_refused_untouched(self):
        path = self.build_v1_library("0.9.0")
        before = db_rows(path, "SELECT * FROM families")
        self.assert_error("STORAGE_ERROR", store.migrate_library_db, path, self.workspace / "backup.db")
        self.assertEqual(db_rows(path, "SELECT * FROM families"), before)
        self.assertFalse((self.workspace / "backup.db").exists())


class SplitDispatchTests(IsolatedTestCase):
    def test_daemon_dispatches_each_split_tool_and_keys_idempotency_by_tool(self):
        registry = Registry(self.workspace)
        owner = "S-owner"
        library_id = registry.create_library(owner)["library_id"]
        service = daemon.WorkspaceDaemon(registry, self.temp / "unused.sock", Event())
        calls = [
            ("create_concept", {"concept_ip": "A", "name": "Alpha", "understanding": "Topic"}),
            ("update_concept", {"concept_ip": "A", "understanding": "Updated"}),
            ("create_entry", {"entry_ip": "A-1", **ENTRY, "request_id": "first"}),
            ("create_entry", {"entry_ip": "A-2", **ENTRY, "explanation": "@A-1"}),
            ("update_entry", {"entry_ip": "A-1", "belief": "Revised"}),
            ("ack_review", {"entry_ip": "A-2", "target_ip": "A-1", "reason": "Premise still fits."}),
            ("differentiate_concept", {"concept_ip": "A", "new_concept_ip": "B", "name": "Beta",
                                       "understanding": "Part", "entry_ips": ["A-2"]}),
            ("move_entry", {"entry_ip": "B-2", "target_concept_ip": "A"}),
            ("readdress_concept", {"concept_ip": "A", "new_concept_ip": "C"}),
            ("merge_concept", {"concept_ip": "B", "target_concept_ip": "C"}),
            ("delete_entry", {"entry_ip": "C-2"}),
            ("delete_concept", {"concept_ip": "C", "cascade": True}),
        ]
        for name, args in calls:
            receipt = service.tool(owner, name, args)
            self.assertTrue(render.render_tool_result(name, receipt).startswith(f"{name} "))
            if args.get("request_id") == "first":
                self.assertEqual(service.tool(owner, name, args), receipt)
                self.assert_error("IDEMPOTENCY_CONFLICT", service.tool, owner, "update_entry",
                                  {"entry_ip": "A-1", "belief": "Other", "request_id": "first"})
        self.assertEqual(service.tool(owner, "view_index", {})["concepts"], [])
        self.assertEqual(db_rows(registry.library_path(library_id), "SELECT tool FROM audit_log ORDER BY seq"),
                         [(name,) for name, _ in calls])
        self.assertEqual(db_rows(registry.library_path(library_id), "SELECT tool FROM idempotency_records"),
                         [("create_entry",)])
        for old in ("write_entry", "manage_concept"):
            self.assertEqual(self.assert_error("INVALID_ARGUMENT", service.tool, owner, old, {}),
                             {"field": "tool", "reason": "unknown tool"})


class DaemonMigrationAndChannelTests(DaemonTestCase):
    def test_daemon_startup_migrates_live_v1_libraries_after_a_snapshot(self):
        owner, library_id = self.library(name="知衡")
        self.seed(owner, "A", confidence="medium")
        owner.close()
        self.assertEqual(self.admin("stop-daemon")["status"], "stopped")
        path = self.library_path(library_id)
        downgrade_to_v1(path)
        inspected = self.admin("inspect", library_id)
        self.assertEqual(inspected["schema_version"], "2.2.0")
        self.assertEqual(inspected["concepts"][0]["name"], "A")
        self.assertEqual(inspected["concepts"][0]["entries"][0]["confidence"], "medium")
        backup, = self.snapshots.glob(f"{library_id}-pre-v2-migration-*.db")
        self.assertEqual(db_rows(backup, "SELECT confidence FROM entries"), [("中",)])

    def test_default_text_channel_carries_only_the_rendered_view(self):
        frontend = self.mcp(result_channel=None)
        frontend.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "acceptance", "version": "1"}})
        frontend.send("notifications/initialized", notification=True)
        result = frontend.tool("bind_library", {"name": "知衡"})
        self.assertEqual(set(result), {"content", "isError"})
        self.assertFalse(result["isError"])
        text = result["content"][0]["text"]
        self.assertTrue(text.startswith("Bound to library L-"))
        frontend.tool("create_concept", {"concept_ip": "A", "name": "Alpha", "understanding": "U"})
        index = frontend.tool("view_index", {})["content"][0]["text"]
        self.assertIn('<coglib:beliefs view="index" library="知衡"', index)
        self.assertIn("## A — Alpha", index.splitlines())
        error = frontend.tool("query_concept", {"concept_ip": "MISSING"})
        self.assertEqual(set(error), {"content", "isError"})
        self.assertTrue(error["isError"])
        self.assertTrue(error["content"][0]["text"].startswith("[error CONCEPT_NOT_FOUND]"))

    def test_admin_brief_prints_the_filled_attention_brief(self):
        _, library_id = self.library(name="知衡")
        payload = self.admin("brief", library_id)
        self.assertEqual(payload["brief"], contract.build_attention_brief(library_id, "知衡"))
        result = subprocess.run(
            [str(ADMIN), "--workspace", str(self.workspace), "brief", library_id],
            cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, timeout=PROCESS_TIMEOUT, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, payload["brief"] + "\n")
        self.admin("brief", "L-MISSING", code="LIBRARY_NOT_FOUND")
