"""Acceptance §VIII.5 and §VIII.7: contract, validation, and reference lexing."""

from copy import deepcopy
import json
import re
import tomllib

from coglib import __version__
from coglib import contract, errors, tokens
from coglib.mcp_stdio import _Frontend
from tests import CONTRACT, ENTRY, ROOT, IsolatedTestCase

try:
    from jsonschema import Draft202012Validator
except ImportError:
    Draft202012Validator = None


SPLIT_REQUIRED = {
    "create_entry": ["entry_ip", "belief", "confidence", "explanation", "evidence_chain"],
    "update_entry": ["entry_ip"],
    "delete_entry": ["entry_ip"],
    "consolidate_entries": ["source_entry_ips", "entry_ip", "belief", "confidence", "explanation", "evidence_chain"],
    "ack_review": ["entry_ip", "reason"],
    "create_concept": ["concept_ip", "name", "understanding"],
    "update_concept": ["concept_ip"],
    "readdress_concept": ["concept_ip", "new_concept_ip"],
    "delete_concept": ["concept_ip"],
    "move_entry": ["entry_ip", "target_concept_ip"],
    "differentiate_concept": ["concept_ip", "new_concept_ip", "name", "understanding", "entry_ips"],
    "merge_concept": ["concept_ip", "target_concept_ip"],
}
BOARD_REQUIRED = {
    "read_diary": [], "write_diary": ["text"], "edit_diary": ["old_text", "new_text"],
    "close_diary": [], "set_goal": ["text"], "set_focus": ["concept_ips"],
}
CONVENIENCE_REQUIRED = {
    "relate_concepts": ["concept_ip", "other_concept_ip"],
    "unrelate_concepts": ["concept_ip", "other_concept_ip"],
}
REQUIRED = {
    "coglib_guide": [], "list_libraries": [], "bind_library": [], "rename_library": ["name"],
    "view_index": [], "query_concept": ["concept_ip"], "query_entry": ["entry_ip"], "search_entries": ["query"],
    "list_reviews": [],
} | SPLIT_REQUIRED | BOARD_REQUIRED | CONVENIENCE_REQUIRED
TOOLS = set(REQUIRED)
READONLY = {"coglib_guide", "list_libraries", "view_index", "search_entries", "list_reviews", "read_diary"}
CONTENT_READ = {"query_concept", "query_entry"}
SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in CONTRACT["tools"]}


class ContractTests(IsolatedTestCase):
    def assert_validation(self, tool, arguments, valid):
        before = deepcopy(arguments)
        if Draft202012Validator is not None:
            self.assertEqual(Draft202012Validator(SCHEMAS[tool]).is_valid(arguments), valid)
        if valid:
            self.assertEqual(contract.validate_tool_args(tool, arguments), before)
        else:
            details = self.assert_error("INVALID_ARGUMENT", contract.validate_tool_args, tool, arguments)
            self.assertTrue(details["field"].startswith("arguments"))
            self.assertTrue(details["reason"])
        self.assertEqual(arguments, before)

    def test_contract_has_exact_tools_classification_and_error_envelopes(self):
        self.assertEqual(contract.SERVER_NAME, "coglib")
        self.assertEqual(contract.SERVER_VERSION, CONTRACT["version"])
        self.assertEqual(len(CONTRACT["tools"]), 29)
        self.assertEqual(set(SCHEMAS), TOOLS)
        self.assertEqual([tool["name"] for tool in contract.TOOLS], list(SCHEMAS))
        self.assertEqual(contract.STRICTLY_READONLY_TOOLS, READONLY)
        self.assertCountEqual(CONTRACT["strictly_readonly_tools"], READONLY)
        self.assertEqual(contract.CONTENT_READ_TOOLS, CONTENT_READ)
        self.assertCountEqual(CONTRACT["content_read_tools"], CONTENT_READ)
        self.assertEqual(contract.UNBOUND_TOOLS, {"coglib_guide", "list_libraries", "bind_library"})
        self.assertEqual(contract.BOUND_TOOLS, TOOLS - contract.UNBOUND_TOOLS)
        self.assertEqual(CONTRACT["bound_tools"], [
            "rename_library", "view_index", "query_concept", "query_entry", "search_entries", "list_reviews",
            *SPLIT_REQUIRED, *BOARD_REQUIRED, *CONVENIENCE_REQUIRED,
        ])
        constants = {name: value for name, value in vars(errors).items() if name.isupper()}
        self.assertEqual(len(constants), 36)
        self.assertEqual(constants, {code: code for code in CONTRACT["error_contract"]["codes"]})
        self.assertEqual(contract.ERROR_CODES, CONTRACT["error_contract"]["codes"])
        error_details = {
            "CONCEPT_FULL": {"concept_ip": "DESTINATION"},
            "READ_BEFORE_UPDATE": {"entry_ip": "A-1"},
            "READ_BEFORE_CONSOLIDATE": {"entry_ips": "A-1, A-2"},
            "READ_BEFORE_ACK": {"entry_ip": "A-1"},
        }
        for code, message in contract.ERROR_CODES.items():
            with self.subTest(code=code):
                self.assertTrue(message.strip())
                details = error_details.get(code, {})
                payload = contract.error(code, **details).to_payload()
                self.assertEqual(payload, {"code": code, "message": message.format(**details), "details": details})

    def test_packaged_contract_and_version_agree_with_repository_specs(self):
        self.assertEqual((ROOT / "coglib" / "contract.json").read_bytes(),
                         (ROOT / "docs" / "contract.json").read_bytes())
        self.assertEqual(contract.BOARD_TEXTS, CONTRACT["board_texts"])
        self.assertEqual(contract.RENDER_TEXTS, CONTRACT["render_texts"])
        self.assertEqual(__version__, contract.SERVER_VERSION)
        self.assertEqual(tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"], __version__)

    def test_advertised_schemas_are_flat_and_keep_exact_required_lists(self):
        frontend = _Frontend(self.workspace)
        response = frontend.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        advertised = {tool["name"]: tool for tool in response["result"]["tools"]}
        self.assertNotIn("write_entries", advertised)
        self.assertEqual(set(advertised), TOOLS)
        self.assertEqual({name: tool["description"] for name, tool in advertised.items()},
                         {tool["name"]: tool["description"] for tool in CONTRACT["tools"]})
        self.assertEqual({name for name, tool in advertised.items() if tool.get("annotations", {}).get("readOnlyHint")},
                         READONLY)
        for tool in contract.TOOLS:
            name, schema = tool["name"], tool["inputSchema"]
            with self.subTest(tool=name):
                self.assertIs(contract.wire_input_schema(schema), schema)
                self.assertEqual(advertised[name]["inputSchema"], schema)
                self.assertFalse({"oneOf", "anyOf", "allOf"} & schema.keys())
                self.assertEqual(schema.get("required", []), REQUIRED[name])
                if name in SPLIT_REQUIRED:
                    self.assertIs(schema["additionalProperties"], False)
                    self.assertIn("request_id", schema["properties"])
                    self.assertNotIn("action", schema["properties"])

    def test_removed_tools_are_unknown_in_validation_and_mcp(self):
        frontend = _Frontend(self.workspace, result_channel="both")
        for name in ("write_entry", "manage_concept"):
            with self.subTest(tool=name):
                details = {"field": "tool", "reason": "unknown tool"}
                self.assertEqual(self.assert_error("INVALID_ARGUMENT", contract.validate_tool_args, name, {}), details)
                response = frontend.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}})
                self.assertTrue(response["result"]["isError"])
                self.assertEqual(response["result"]["structuredContent"], contract.error("INVALID_ARGUMENT", **details).to_payload())

    def test_capacity_guidance_is_reserved_for_the_wall_and_guide(self):
        frontend = _Frontend(self.workspace)
        response = frontend.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        descriptions = {tool["name"]: tool["description"] for tool in response["result"]["tools"]}
        descriptions.update(contract_card=contract.ADAPTER_TEXTS["contract_card"],
                            attention_usage=contract.ATTENTION_USAGE)
        capacity = CONTRACT["confirmed_requirements"]["capacity_per_concept"]
        for surface, text in descriptions.items():
            with self.subTest(surface=surface):
                self.assertNotRegex(text, rf"(?i)\b(?:{capacity} beliefs|at most {capacity}|ten beliefs)\b")

        guide = frontend.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                 "params": {"name": "coglib_guide", "arguments": {}}})
        self.assertIn(f"at most {capacity} live entries", guide["result"]["content"][0]["text"])

    def test_initialization_guide_and_brief_carry_the_v2_guidance(self):
        instructions = CONTRACT["initialize_instructions"]
        manual = CONTRACT["guide_manual"]
        self.assertEqual(contract.INITIALIZE_INSTRUCTIONS, instructions)
        self.assertEqual(contract.GUIDE_MANUAL, manual)
        # Claude Code truncates server instructions at 4096 characters; v2 keeps them to a short contract note.
        self.assertLess(len(instructions), 600)
        for guidance in ("persistent cognitive library", "concepts and beliefs", "library_id",
                         "When the user asks you to work with a coglib library, call bind_library",
                         "list_libraries", "view_index", "coglib_guide"):
            self.assertIn(guidance, instructions)
        self.assertIn("call bind_library with library_id {library_id}", CONTRACT["adapter_texts"]["resume"])
        self.assertEqual(contract.build_guide_payload(), {
            "server_name": "coglib", "version": CONTRACT["version"], "initialize_instructions": instructions,
            "guide_manual": manual, "epistemic_example": CONTRACT["epistemic_example"],
        })
        brief = contract.build_attention_brief("L-1", "知衡")
        self.assertEqual(brief, CONTRACT["attention_brief"].format(
            library_name="知衡", library_id="L-1", attention_usage=CONTRACT["attention_usage"],
        ))
        self.assertNotIn("{library_", brief)
        self.assertLess(len(brief), 10000)
        self.assertTrue(contract.build_attention_brief("L-2", None).startswith("L-2 (L-2) is"))

    def test_system_section_joins_brief_contract_card_and_renewal(self):
        texts = CONTRACT["adapter_texts"]
        for library_id, name in (("L-1", "知衡"), ("L-2", "x {attention_usage} {renew} {contract_card} {library_id}"),
                                 ("L-{attention_usage}", None)):
            with self.subTest(library_id=library_id, name=name):
                label = name or library_id
                brief = CONTRACT["attention_brief"].format(
                    library_name=label, library_id=library_id, attention_usage=CONTRACT["attention_usage"],
                )
                renew = texts["renew"].format(library_id=library_id)
                self.assertEqual(contract.build_attention_brief(library_id, name), brief)
                self.assertEqual(contract.build_system_section(library_id, name), texts["system_section"].format(
                    library_name=label, library_id=library_id, attention_brief=brief,
                    contract_card=texts["contract_card"], renew=renew,
                ))
        section = contract.build_system_section("L-1", "知衡")
        self.assertIn("call bind_library with library_id L-1", section)
        self.assertNotIn("{", section)
        for rule in ("uppercase letters A-Z only", "belief 1000",
                     "explanation 6000", "evidence_chain 4000", "understanding 500", "ack_review"):
            self.assertIn(rule, texts["contract_card"])
        self.assertTrue(contract.build_system_section("L-3", None).startswith("# coglib: L-3\n\nL-3 (L-3) is"))

    def test_standing_section(self):
        texts = contract.ADAPTER_TEXTS
        section = contract.build_standing_section()
        self.assertEqual(section, "\n\n".join(("# coglib", texts["standing_identity"], contract.ATTENTION_USAGE,
                                              texts["contract_card"], texts["standing_renew"])))
        self.assertTrue(section.startswith("# coglib\n\nThis applies only after"))
        self.assertNotIn("{", section)
        self.assertIn(texts["contract_card"], section)

    def test_product_text_is_english(self):
        cjk = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")
        allowed = {"schema_migration"}  # documents the v1 confidence values being mapped

        def walk(value, path):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key not in allowed:
                        yield from walk(item, f"{path}.{key}")
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    yield from walk(item, f"{path}[{index}]")
            elif isinstance(value, str) and cjk.search(value):
                yield path

        self.assertEqual(list(walk(CONTRACT, "contract")), [])

    def test_tool_descriptions_explain_the_aui_tags(self):
        descriptions = {tool["name"]: tool["description"] for tool in CONTRACT["tools"]}
        guidance = {
            "view_index": "and the index of concepts, as a <coglib:beliefs> view",
            "query_concept": "as a <coglib:beliefs> view (with <coglib:review_alert> for pending reviews in it)",
            "query_entry": "as a <coglib:beliefs> view (with <coglib:review_alert> if the entry has pending reviews)",
            "search_entries": "Returns a <coglib:beliefs> view",
            "create_entry": "<coglib:review_alert>",
        }
        for tool, sentence in guidance.items():
            with self.subTest(tool=tool):
                self.assertIn(sentence, descriptions[tool])
        self.assertIn("not by time, session or capacity", descriptions["differentiate_concept"])

    def test_concept_texts_give_concrete_examples_and_a_grain_heuristic(self):
        descriptions = {tool["name"]: tool for tool in CONTRACT["tools"]}
        create = descriptions["create_concept"]
        description = create["description"]
        grain = "If you cannot state its understanding without listing sub-topics, it is too broad"
        self.assertIn("concrete or abstract", description)
        self.assertIn("the user you work with, this codebase, a specific bug", description)
        self.assertIn(grain, description)
        self.assertRegex(description, r"[Ii]f it would only ever hold one belief, that belief (probably )?belongs in a broader concept")
        # Concrete examples come before abstract ones, so the word "concept" is not read as abstract-only.
        self.assertLess(description.index("the user you work with"), description.index("a method"))
        understanding = create["inputSchema"]["properties"]["understanding"]["description"]
        self.assertIn("as a whole, in a few sentences", understanding)
        self.assertTrue(understanding.endswith("Up to 500 characters."))
        self.assertLess(len(description), 4096)

    def test_all_eighteen_examples_pass_both_argument_validators(self):
        self.assertEqual(len(CONTRACT["example_tool_calls"]), 19)
        self.assertEqual({example["name"] for example in CONTRACT["example_tool_calls"]},
                         TOOLS - BOARD_REQUIRED.keys() - CONVENIENCE_REQUIRED.keys()
                         - {"delete_concept", "readdress_concept", "list_reviews"})
        if Draft202012Validator is not None:
            for schema in SCHEMAS.values():
                Draft202012Validator.check_schema(schema)
        for example in CONTRACT["example_tool_calls"]:
            with self.subTest(example=example):
                self.assert_validation(example["name"], example["arguments"], True)

    def test_invalid_branches_types_and_strict_address_boundaries(self):
        move = {"entry_ip": "A-1", "target_concept_ip": "B"}
        merge = {"concept_ip": "A", "target_concept_ip": "B"}
        update = {"entry_ip": "A-1"}
        cases = [
            ("query_concept", {"concept_ip": "A\n"}),
            ("query_entry", {"entry_ip": "A-1\n"}),
            ("query_entry", {"entry_ip": "A-0"}),
            ("query_entry", {"entry_ip": "A-01"}),
            ("query_entry", {"entry_ip": "A-1000000000"}),
            ("query_entry", {"entry_ip": "a-1"}),
            ("merge_concept", merge | {"entry_number_map": {"A-1\n": 2}}),
            ("bind_library", {"library_id": ""}),
            ("bind_library", {"name": "new", "reason": "take over"}),
            ("bind_library", {"library_id": "L-1", "name": "new", "reason": "take over"}),
            ("bind_library", {"library_id": " \t\n"}),
            ("bind_library", {"name": "", "request_id": "a"}),
            ("rename_library", {}),
            ("rename_library", {"name": " \t\n　"}),
            ("rename_library", {"name": "新名称", "request_id": "\n "}),
            ("rename_library", {"name": "新名称", "library_id": "L-1"}),
            ("search_entries", {"query": "\t \n　"}),
            ("list_libraries", {"query": ""}),
            ("view_index", {"expanded_concepts": list("ABCDEFGHIJKLMNOP")}),
            ("view_index", {"expanded_concepts": ["A", "A"]}),
            ("view_index", {"expanded_concepts": ["A\n"]}),
            ("set_focus", {"concept_ips": list("ABCDEFGHIJK")}),
            ("set_focus", {"concept_ips": ["A", "A"]}),
            ("update_entry", update | {"confidence": "High"}),
            ("update_entry", update | {"confidence": "高"}),
            ("create_entry", {"entry_ip": "A-1", "belief": "incomplete"}),
            ("delete_entry", {"entry_ip": "A-1", "belief": "stray"}),
            ("coglib_guide", {"stray": 1}),
            ("delete_concept", {"concept_ip": "A", "cascade": 1}),
            ("create_concept", {"concept_ip": "A", "name": "A", "understanding": "\n "}),
            ("differentiate_concept", {"concept_ip": "A", "new_concept_ip": "B",
                               "name": "B", "understanding": "topic", "entry_ips": ["A-1", "A-1"]}),
            ("differentiate_concept", {"concept_ip": "A", "new_concept_ip": "B",
                               "understanding": "topic", "entry_ips": ["A-1"]}),
            ("create_concept", {"concept_ip": "A", "understanding": "no name"}),
            ("create_concept", {"concept_ip": "A", "name": "n" * 121, "understanding": "u"}),
            ("create_concept", {"concept_ip": "A", "name": "n", "understanding": "u" * 501}),
            ("update_concept", {"concept_ip": "A", "topic_description": "v1"}),
            ("readdress_concept", {"concept_ip": "A", "new_concept_ip": "B", "name": "B"}),
            ("merge_concept", {"concept_ip": "A", "target_concept_ip": "B", "name": "B"}),
            ("differentiate_concept", {"action": "split", "concept_ip": "A", "new_concept_ip": "B",
                               "name": "B", "understanding": "u", "entry_ips": ["A-1"]}),
        ]
        for invalid in (True, 0, 1000000000):
            cases.extend([
                ("move_entry", move | {"target_entry_number": invalid}),
                ("merge_concept", merge | {"entry_number_map": {"A-1": invalid}}),
            ])
        cases.extend(("search_entries", {"query": "x", "limit": limit}) for limit in (False, 0, 51))
        for tool, arguments in cases:
            with self.subTest(tool=tool, arguments=arguments):
                self.assert_validation(tool, arguments, False)

        for number in (1, 999999999):
            with self.subTest(number=number):
                self.assert_validation("move_entry", move | {"target_entry_number": number}, True)
                self.assert_validation("merge_concept", merge | {"entry_number_map": {"A-1": number}}, True)
                self.assert_validation("query_entry", {"entry_ip": f"A-{number}"}, True)
        self.assert_validation("view_index", {"expanded_concepts": []}, True)
        self.assert_validation("set_focus", {"concept_ips": []}, True)
        self.assert_validation("set_focus", {"concept_ips": list("ABCDEFGHIJ")}, True)
        self.assert_validation("create_concept", {"concept_ip": "A", "name": "名" * 120,
                                                  "understanding": "理" * 500}, True)
        self.assert_validation("update_concept", {"concept_ip": "A", "name": "renamed"}, True)
        self.assert_validation("update_concept", {"concept_ip": "A", "understanding": "u"}, True)
        self.assert_validation("view_index", {"expanded_concepts": list("ABCDEFGHIJKLMNO")}, True)
        self.assert_validation("search_entries", {"query": "x", "limit": 50}, True)
        self.assert_validation("rename_library", {"name": " 主体 🙂 "}, True)
        self.assertEqual(
            {key: value for key, value in SCHEMAS["rename_library"]["properties"]["name"].items()
             if key != "description"},
            {key: value for key, value in SCHEMAS["bind_library"]["oneOf"][0]["properties"]["name"].items()
             if key != "description"},
        )

    def test_text_limits_are_unicode_code_points_not_bytes(self):
        create = {"entry_ip": "A-1", **ENTRY}
        update = {"entry_ip": "A-1"}
        for field, limit in (("belief", 1000), ("explanation", 6000), ("evidence_chain", 4000)):
            exact = "汉🙂" * (limit // 2)
            for tool, base in (("create_entry", create), ("update_entry", update)):
                with self.subTest(field=field, tool=tool):
                    self.assert_validation(tool, base | {field: exact}, True)
                    self.assert_validation(tool, base | {field: exact + "界"}, False)
                    self.assert_validation(tool, base | {field: ""}, False)
                    self.assert_validation(tool, base | {field: " \t\n　"}, False)

    def test_invalid_arguments_tell_the_caller_what_to_change(self):
        concept_ip = "must be uppercase letters A-Z only (no digits, underscores or hyphens), e.g. METHOD"
        entry_ip = ("must be a concept IP, a hyphen and a number from 1, e.g. METHOD-3 "
                    "(concept IP in uppercase letters A-Z only)")
        cases = [
            ("create_entry", {"entry_ip": "A-1", "belief": "b", "confidence": "low"}, "arguments",
             CONTRACT["error_contract"]["invalid_argument_reasons"]["missing_with_example"].format(
                 fields="explanation, evidence_chain", example=json.dumps(CONTRACT["epistemic_example"]["arguments"],
                                                                          ensure_ascii=False))),
            ("delete_entry", {"entry_ip": "A-1", "action": "delete"}, "arguments.action",
             "unexpected field action; this tool accepts: entry_ip, request_id"),
            ("update_entry", {"entry_ip": "A-1", "belief": "🙂" * 1001}, "arguments.belief",
             "1001 characters; the limit is 1000"),
            ("update_concept", {"concept_ip": "A", "understanding": " \t　"}, "arguments.understanding",
             "must contain non-whitespace text"),
            ("update_entry", {"entry_ip": "A-1", "belief": ""}, "arguments.belief",
             "must contain non-whitespace text"),
            ("query_concept", {"concept_ip": "AA_1"}, "arguments.concept_ip", concept_ip),
            ("query_concept", {"concept_ip": "AA\n"}, "arguments.concept_ip", concept_ip),
            ("query_entry", {"entry_ip": "AA-0"}, "arguments.entry_ip", entry_ip),
            ("query_entry", {"entry_ip": "AA-1\n"}, "arguments.entry_ip", entry_ip),
            ("merge_concept", {"concept_ip": "A", "target_concept_ip": "B", "entry_number_map": {"A-0": 2}},
             "arguments.entry_number_map.A-0", entry_ip),
            ("update_entry", {"entry_ip": "A-1", "confidence": "High"}, "arguments.confidence",
             "must be one of: high, medium, low"),
            ("update_entry", {"entry_ip": "A-1", "request_id": "retry"}, "arguments",
             "give at least one of: belief, confidence, explanation, evidence_chain"),
            ("update_concept", {"concept_ip": "A", "request_id": "retry"}, "arguments",
             "give at least one of: name, understanding"),
        ]
        for tool, args, field, reason in cases:
            with self.subTest(tool=tool, field=field, reason=reason):
                self.assertEqual(self.assert_error("INVALID_ARGUMENT", contract.validate_tool_args, tool, args),
                                 {"field": field, "reason": reason})


class TokenizerTests(IsolatedTestCase):
    def test_token_boundaries_and_original_unicode_spans(self):
        prose = "(@A-1), @A-10 @A-10x user@HOST-1 _@A-1 @A-1_more @A-1-more 见@METHOD-1和@METHOD-10。"
        spans = tokens.extract_references(prose)
        self.assertEqual([span.target_ip for span in spans], ["A-1", "A-10", "METHOD-1", "METHOD-10"])
        self.assertEqual([prose[span.start:span.end] for span in spans], ["@A-1", "@A-10", "@METHOD-1", "@METHOD-10"])
        self.assertEqual([span.start for span in spans], [prose.index("@" + span.target_ip) for span in spans])
        self.assertEqual(tokens.extract_references("@A-0 @A-01 @a-1"), [])

    def test_single_pass_rewrite_never_cascades_into_new_text(self):
        original = "见@A-1和(@B-2)，@A-10 @A-10x @A-1 user@A-1"
        mapping = {"A-1": "B-2", "B-2": "C-3"}
        rewritten, counts = tokens.rewrite_references_single_pass(original, mapping)
        self.assertEqual(rewritten, "见@B-2和(@C-3)，@A-10 @A-10x @B-2 user@A-1")
        self.assertEqual(counts, {"A-1": 2, "B-2": 1})
        self.assertEqual(tokens.rewrite_references_single_pass(original, mapping, {"B-2"}),
                         ("见@A-1和(@C-3)，@A-10 @A-10x @A-1 user@A-1", {"B-2": 1}))
