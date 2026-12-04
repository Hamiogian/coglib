"""Contract overlay coverage and public locale behavior."""

import copy
import json
import os
import re
import shutil
from string import Formatter
import subprocess
import sys

from coglib import contract, daemon
from scripts import locale_skeleton
from tests import ADMIN, ROOT, TIMEOUT, DaemonTestCase, IsolatedTestCase


def placeholders(text):
    fields = set()
    for _, name, spec, _ in Formatter().parse(text):
        if name is not None:
            fields.add(name)
            fields.update(placeholders(spec))
    return fields


class LocaleTests(IsolatedTestCase):
    def setUp(self):
        super().setUp()
        self.english = json.loads(locale_skeleton.ENGLISH.read_text(encoding="utf-8"))
        self.overlay = json.loads(locale_skeleton.OVERLAY.read_text(encoding="utf-8"))
        self.keys = locale_skeleton.inventory()

    def check_overlay_value(self, english, overlay, path=()):
        with self.subTest(path=path):
            self.assertIs(type(overlay), type(english))
            if isinstance(english, dict):
                self.assertEqual(overlay.keys(), english.keys())
                for key, value in english.items():
                    self.check_overlay_value(value, overlay[key], (*path, key))
            elif isinstance(english, list):
                self.assertEqual(len(overlay), len(english))
                for index, (before, after) in enumerate(zip(english, overlay)):
                    self.check_overlay_value(before, after, (*path, index))
            elif path[0] == "tools":
                # Schema descriptions are prose, including literal JSON examples.
                if path[-1] != "description":
                    self.assertEqual(overlay, english)
            elif isinstance(english, str):
                try:
                    self.assertEqual(placeholders(overlay), placeholders(english))
                except ValueError as exc:
                    self.fail(f"Invalid format string at {path}: {exc}")

    def test_overlay_covers_inventory_and_uses_same_placeholders(self):
        self.assertTrue(self.keys)
        self.assertEqual(len(self.keys), len(set(self.keys)))
        for key in self.keys:
            with self.subTest(key=key):
                self.assertIsNot(locale_skeleton.value_at(self.english, key), locale_skeleton.MISSING)
        expected = locale_skeleton.build_overlay(self.english, {}, self.keys)
        self.check_overlay_value(expected, self.overlay)
        self.assertEqual(locale_skeleton.OVERLAY.read_bytes(), locale_skeleton.MIRROR.read_bytes())

    def test_skeleton_fills_missing_keys_and_keeps_existing_values(self):
        current = {"initialize_instructions": self.english["initialize_instructions"].upper(),
                   "render_texts": {"no_beliefs": ""}}
        filled = locale_skeleton.build_overlay(self.english, current, self.keys)
        self.assertEqual(filled["initialize_instructions"], current["initialize_instructions"])
        self.assertEqual(filled["render_texts"]["no_beliefs"], "")
        self.assertEqual(filled["render_texts"]["bind_bound"], self.english["render_texts"]["bind_bound"])

    def test_merge_recurses_dicts_and_replaces_all_other_values(self):
        base = {"nested": {"keep": 1, "list": [1, 2], "replace": {"before": True}},
                "scalar": 1, "list": [1, 2]}
        overlay = {"nested": {"list": [], "replace": None, "add": 2}, "scalar": {"now": 3}, "list": [3]}
        original = copy.deepcopy(base)
        self.assertEqual(contract._merge_overlay(base, overlay), {
            "nested": {"keep": 1, "list": [], "replace": None, "add": 2}, "scalar": {"now": 3}, "list": [3],
        })
        self.assertEqual(base, original)

    def run_python(self, *args, locale, cwd=ROOT, data=None):
        env = os.environ.copy()
        env.pop("COGLIB_LOCALE", None)
        if locale is not None:
            env["COGLIB_LOCALE"] = locale
        return subprocess.run([sys.executable, *map(str, args)], cwd=cwd, env=env,
                              input=data, capture_output=True, timeout=TIMEOUT)

    def mcp_output(self, locale, cwd=ROOT):
        requests = (
            {"method": "initialize"},
            {"method": "tools/list"},
            {"method": "tools/call", "params": {"name": "coglib_guide"}},
            {"method": "tools/call", "params": {"name": "create_entry", "arguments": {"entry_ip": "A-1"}}},
        )
        data = b"".join(json.dumps({"jsonrpc": "2.0", "id": index, **request}).encode() + b"\n"
                        for index, request in enumerate(requests))
        process = self.run_python("-m", "coglib.mcp_stdio", "--result-channel", "both",
                                  locale=locale, cwd=cwd, data=data)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(len(process.stdout.splitlines()), len(requests))
        return process.stdout

    def copy_package_with_overlay(self, overlay):
        package = self.temp / "coglib"
        shutil.copytree(ROOT / "coglib", package, ignore=shutil.ignore_patterns("__pycache__"))
        (package / "contract.zh.json").write_text(json.dumps(overlay, ensure_ascii=False), encoding="utf-8")
        return self.temp

    def test_english_skeleton_preserves_mcp_output_bytes(self):
        cwd = self.copy_package_with_overlay(locale_skeleton.build_overlay(self.english, {}, self.keys))
        english = self.mcp_output(None, cwd)
        self.assertEqual(self.mcp_output("en", cwd), english)
        self.assertEqual(self.mcp_output("zh", cwd), english)

    def test_tool_schemas_matches_mcp_wire_schemas_in_both_locales(self):
        tools = copy.deepcopy(self.english["tools"])
        changed_description = tools[0]["description"].upper()
        tools[0]["description"] = changed_description
        cwd = self.copy_package_with_overlay({"tools": tools})
        for locale in ("en", "zh"):
            with self.subTest(locale=locale):
                response = json.loads(self.mcp_output(locale, cwd).splitlines()[1])
                advertised = response["result"]["tools"]
                process = self.run_python(cwd / "coglib" / "bin" / ADMIN.name, "tool-schemas",
                                          locale=locale, cwd=cwd)
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertEqual(json.loads(process.stdout), {
                    "locale": locale,
                    "tools": [{key: tool[key] for key in ("name", "description", "inputSchema")}
                              for tool in advertised],
                })
                self.assertEqual(advertised[0]["description"],
                                 changed_description if locale == "zh" else self.english["tools"][0]["description"])
                self.assertEqual(response["result"]["tools"][2]["inputSchema"]["required"], [])

    def test_view_index_continuation_prompts_in_both_locales(self):
        pages = [{"library_id": "L-1", "library_name": "A", "body": "body", "part": 1,
                  "total_parts": total, "cursor": "0123456789"} for total in (2, 4)]
        for locale, document in (("en", self.english), ("zh", self.overlay)):
            with self.subTest(locale=locale):
                process = self.run_python("-c", """
import json
import sys
from coglib.render import render_tool_result

for page in json.load(sys.stdin):
    print(render_tool_result("view_index", page).split("\\n</coglib:beliefs>\\n", 1)[1])
""", locale=locale, data=json.dumps(pages).encode("utf-8"))
                self.assertEqual(process.returncode, 0, process.stderr)
                self.assertEqual(process.stdout.decode("utf-8").splitlines(), [
                    document["board_texts"][key].format(next_part=2, **page)
                    for key, page in zip(("index_part_more", "index_parts_more"), pages)
                ])

    def test_review_context_and_reaffirmation_render_in_both_locales(self):
        for locale, document in (("en", self.english), ("zh", self.overlay)):
            with self.subTest(locale=locale):
                process = self.run_python("-c", """
import json
from pathlib import Path
import sys
from coglib import store
from coglib.engine import LibraryEngine
from coglib.errors import CoglibError
from coglib.render import render_tool_result

path = Path(sys.argv[1])
store.init_library_db(path, "L-LOCALE", "Review locale")
engine = LibraryEngine(path, "L-LOCALE", seen_entry_ids=set())
engine.manage_concept("create", concept_ip="A", name="A", understanding="前提")
entry = {"belief": "旧前提", "confidence": "medium", "explanation": "解说", "evidence_chain": "证据"}
for number in (1, 2):
    engine.write_entry("create", f"A-{number}", **entry)
for number in range(3, 9):
    engine.write_entry("create", f"A-{number}", **(entry | {
        "belief": "下游信念", "explanation": "依据 @A-1", "evidence_chain": "依据 @A-2",
    }))
removed = render_tool_result("delete_entry", engine.write_entry("delete", "A-2"))
updated = render_tool_result("update_entry", engine.write_entry("update", "A-1", belief="新前提", confidence="high"))
listing = render_tool_result("list_reviews", engine.list_reviews())
engine.view_index()
args = {"entry_ip": "A-3", "reason": "范围改变后，证据仍适用。"}
try:
    engine.mutate("ack_review", args)
except CoglibError as error:
    denied = render_tool_result("ack_review", error.to_payload(), is_error=True)
engine.query_entry("A-3")
acknowledged = render_tool_result("ack_review", engine.mutate("ack_review", args))
print(json.dumps([removed, updated, listing, denied, acknowledged]))
""", self.workspace / f"{locale}.db", locale=locale)
                self.assertEqual(process.returncode, 0, process.stderr)
                removed, updated, listing, denied, acknowledged = json.loads(process.stdout)
                templates = document["render_texts"]
                grey = [templates[key].format(target="A-1", confidence="high", belief="新前提")
                        for key in ("review_grey_group_heading", "review_upstream_belief", "review_grey_guidance")]
                black = [templates[key].format(target="A-2")
                         for key in ("review_black_group_heading", "review_black_guidance")]
                for line in grey:
                    self.assertIn(line, updated)
                    self.assertIn(line, listing)
                for line in black:
                    self.assertIn(line, removed)
                    self.assertIn(line, listing)
                self.assertLess(listing.index(black[0]), listing.index(grey[0]))
                for receipt in (removed, updated):
                    self.assertIn(templates["review_group_more"].format(count=1), receipt)
                    self.assertIn(templates["review_downstream_entry"].format(
                        entry_ip="A-3", confidence="medium", belief="下游信念",
                    ), receipt)
                self.assertIn(templates["review_citation_excerpt"].format(
                    field=templates["review_field_explanation"], excerpt="依据 @A-1",
                ), updated)
                self.assertIn(templates["review_citation_excerpt"].format(
                    field=templates["review_field_evidence_chain"], excerpt="依据 @A-2",
                ), removed)
                self.assertIn(document["error_contract"]["codes"]["READ_BEFORE_ACK"].format(entry_ip="A-3"), denied)
                self.assertEqual(acknowledged.splitlines()[1], templates["review_reaffirmed"].format(
                    reason="范围改变后，证据仍适用。",
                ))

    def test_bind_hook_recognizes_the_active_receipt_template(self):
        template = self.english["render_texts"]["bind_bound"]
        template = re.sub(r"^[^{]+", lambda match: match[0].upper(), template)
        cwd = self.copy_package_with_overlay({"render_texts": {"bind_bound": template}})
        process = self.run_python("-c", """
from coglib.adapter import parse_bind_result
from coglib.render import render_tool_result

receipt = render_tool_result("bind_library", {"status": "bound", "library_id": "L-1", "library_name": "A"})
assert parse_bind_result([{"type": "text", "text": receipt}]) == "L-1"
print(receipt)
""", locale="zh", cwd=cwd)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertEqual(process.stdout.decode().rstrip(), template.format(library_id="L-1", name="A"))

    def test_unknown_locale_fails_at_contract_import(self):
        process = self.run_python("-c", "from coglib import contract", locale="unknown")
        self.assertNotEqual(process.returncode, 0)
        self.assertIn(b"Unknown COGLIB_LOCALE 'unknown'; expected 'en' or 'zh'.", process.stderr)

    def test_admin_status_reports_locale_without_daemon(self):
        process = self.run_python(ADMIN, "--workspace", self.workspace, "--json", "status", locale="zh")
        self.assertEqual(process.returncode, 0, process.stderr)
        status = json.loads(process.stdout)
        self.assertFalse(status["running"])
        self.assertEqual(status["locale"], "zh")


class DaemonLocaleTests(DaemonTestCase):
    def test_hello_and_admin_status_report_running_daemon_locale(self):
        with daemon.DaemonClient(self.start(), timeout=TIMEOUT) as client:
            hello = client.request("hello")
            self.assertTrue(hello["session_id"])
            self.assertEqual(hello["locale"], contract.LOCALE)
        self.assertEqual(self.admin("status")["locale"], contract.LOCALE)
