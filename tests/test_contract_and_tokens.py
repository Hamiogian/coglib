"""Acceptance §VIII.5 and §VIII.7: contract, validation, and reference lexing."""

from copy import deepcopy
import re
import tomllib

from coglib import __version__
from coglib import contract, errors, tokens
from tests import CONTRACT, ENTRY, ROOT, IsolatedTestCase

try:
    from jsonschema import Draft202012Validator
except ImportError:
    Draft202012Validator = None


TOOLS = {
    "coglib_guide", "list_libraries", "bind_library", "view_index", "query_family",
    "query_entry", "search_entries", "write_entry", "manage_family", "rename_library",
}
READONLY = {"coglib_guide", "list_libraries", "view_index", "search_entries"}
CONTENT_READ = {"query_family", "query_entry"}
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

    def test_contract_has_ten_tools_and_exact_classification_and_error_envelopes(self):
        self.assertEqual(contract.SERVER_NAME, "coglib")
        self.assertEqual(contract.SERVER_VERSION, "1.2.0")
        self.assertEqual(len(CONTRACT["tools"]), 10)
        self.assertEqual(set(SCHEMAS), TOOLS)
        self.assertEqual(contract.TOOLS, CONTRACT["tools"])
        self.assertEqual(contract.STRICTLY_READONLY_TOOLS, READONLY)
        self.assertCountEqual(CONTRACT["strictly_readonly_tools"], READONLY)
        self.assertEqual(contract.CONTENT_READ_TOOLS, CONTENT_READ)
        self.assertCountEqual(CONTRACT["content_read_tools"], CONTENT_READ)
        self.assertEqual(contract.UNBOUND_TOOLS, {"coglib_guide", "list_libraries", "bind_library"})
        self.assertEqual(contract.BOUND_TOOLS, TOOLS - contract.UNBOUND_TOOLS)
        constants = {name: value for name, value in vars(errors).items() if name.isupper()}
        self.assertEqual(len(constants), 25)
        self.assertEqual(constants, {code: code for code in CONTRACT["error_contract"]["codes"]})
        self.assertEqual(contract.ERROR_CODES, CONTRACT["error_contract"]["codes"])
        for code, message in contract.ERROR_CODES.items():
            with self.subTest(code=code):
                self.assertTrue(message.strip())
                self.assertEqual(contract.error(code).to_payload(), {"code": code, "message": message, "details": {}})

    def test_packaged_contract_and_version_agree_with_repository_specs(self):
        self.assertEqual((ROOT / "coglib" / "contract.json").read_bytes(),
                         (ROOT / "docs" / "contract.json").read_bytes())
        self.assertEqual(__version__, contract.SERVER_VERSION)
        self.assertEqual(tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"], __version__)

    def test_initialization_and_guide_match_the_design_verbatim(self):
        design = (ROOT / "docs" / "design.md").read_text(encoding="utf-8")

        def extract_quote(heading: str) -> str:
            section = design.split(heading, 1)[1]
            quote = section.split("\n### ", 1)[0].strip().splitlines()
            return "\n".join(re.sub(r"^> ?", "", line) for line in quote)

        expected = extract_quote("### 面向 AI 的初始化说明（`initialize_instructions`）")
        expected_manual = extract_quote("### 完整认知与操作手册（`guide_manual`）")
        self.assertEqual(CONTRACT["initialize_instructions"], expected)
        self.assertEqual(contract.INITIALIZE_INSTRUCTIONS, expected)
        self.assertEqual(CONTRACT["guide_manual"], expected_manual)
        self.assertEqual(contract.GUIDE_MANUAL, expected_manual)
        self.assertLess(len(expected), 800)
        expected_guide = {
            "server_name": "coglib", "version": "1.2.0", "initialize_instructions": expected,
            "guide_manual": expected_manual, "epistemic_example": CONTRACT["epistemic_example"],
        }
        self.assertEqual(contract.build_guide_payload(), expected_guide)
        for guidance in (
            "个人活体知识 Wiki", "才是跨会话连续的“你”", "把注意力持续锚定在 coglib 上",
            "开局与恢复先对齐自我", "认知一变即刻写回", "不必攒到任务末尾",
            "<coglib:self_beliefs>", "<coglib:review_alert>", "coglib_guide",
        ):
            self.assertIn(guidance, expected)
        for detail in ("一、如何开始与接续主体", "三、何时停下来更新认知", "六、@IP 反向传播与两级待复核"):
            self.assertIn(detail, expected_manual)

    def test_tool_descriptions_explain_the_aui_tags(self):
        descriptions = {tool["name"]: tool["description"] for tool in CONTRACT["tools"]}
        guidance = {
            "view_index": "结果以 <coglib:self_beliefs> 认知视图呈现（存在待复核时附 <coglib:review_alert>）。",
            "query_family": "结果以 <coglib:self_beliefs> 认知视图呈现（存在关联待复核时附 <coglib:review_alert>）。",
            "query_entry": "结果以 <coglib:self_beliefs> 认知视图呈现（存在该条待复核时附 <coglib:review_alert>）。",
            "search_entries": "结果以 <coglib:self_beliefs> 视图呈现完整信条、置信度、命中字段与片段（有下一页时附游标）。",
            "write_entry": "库内仍有未解决项时在回执末尾以 <coglib:review_alert> 提醒。",
            "manage_family": "库内仍有未解决待复核时在回执末尾以 <coglib:review_alert> 提醒。",
        }
        for tool, sentence in guidance.items():
            with self.subTest(tool=tool):
                self.assertIn(sentence, descriptions[tool])

    def test_all_sixteen_examples_pass_both_argument_validators(self):
        self.assertEqual(len(CONTRACT["example_tool_calls"]), 16)
        self.assertEqual({example["name"] for example in CONTRACT["example_tool_calls"]}, TOOLS)
        if Draft202012Validator is not None:
            for schema in SCHEMAS.values():
                Draft202012Validator.check_schema(schema)
        for example in CONTRACT["example_tool_calls"]:
            with self.subTest(example=example):
                self.assert_validation(example["name"], example["arguments"], True)

    def test_invalid_branches_types_and_strict_address_boundaries(self):
        move = {"action": "move_entry", "entry_ip": "A-1", "target_family_ip": "B"}
        merge = {"action": "merge", "family_ip": "A", "target_family_ip": "B"}
        update = {"action": "update", "entry_ip": "A-1"}
        cases = [
            ("query_family", {"family_ip": "A\n"}),
            ("query_entry", {"entry_ip": "A-1\n"}),
            ("query_entry", {"entry_ip": "A-0"}),
            ("query_entry", {"entry_ip": "A-01"}),
            ("query_entry", {"entry_ip": "A-1000000000"}),
            ("query_entry", {"entry_ip": "a-1"}),
            ("manage_family", merge | {"entry_number_map": {"A-1\n": 2}}),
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
            ("view_index", {"expanded_families": list("ABCDEFGHIJKLMNOP")}),
            ("view_index", {"expanded_families": ["A", "A"]}),
            ("view_index", {"expanded_families": ["A\n"]}),
            ("write_entry", update),
            ("write_entry", update | {"request_id": "retry"}),
            ("write_entry", update | {"confidence": "high"}),
            ("write_entry", {"action": "create", "entry_ip": "A-1", "belief": "incomplete"}),
            ("write_entry", {"action": "delete", "entry_ip": "A-1", "belief": "stray"}),
            ("coglib_guide", {"stray": 1}),
            ("manage_family", {"action": "delete", "family_ip": "A", "cascade": 1}),
            ("manage_family", {"action": "create", "family_ip": "A", "topic_description": "\n "}),
            ("manage_family", {"action": "split", "family_ip": "A", "new_family_ip": "B",
                               "topic_description": "topic", "entry_ips": ["A-1", "A-1"]}),
        ]
        for invalid in (True, 0, 1000000000):
            cases.extend([
                ("manage_family", move | {"target_entry_number": invalid}),
                ("manage_family", merge | {"entry_number_map": {"A-1": invalid}}),
            ])
        cases.extend(("search_entries", {"query": "x", "limit": limit}) for limit in (False, 0, 51))
        for tool, arguments in cases:
            with self.subTest(tool=tool, arguments=arguments):
                self.assert_validation(tool, arguments, False)

        for number in (1, 999999999):
            with self.subTest(number=number):
                self.assert_validation("manage_family", move | {"target_entry_number": number}, True)
                self.assert_validation("manage_family", merge | {"entry_number_map": {"A-1": number}}, True)
                self.assert_validation("query_entry", {"entry_ip": f"A-{number}"}, True)
        self.assert_validation("view_index", {"expanded_families": []}, True)
        self.assert_validation("view_index", {"expanded_families": list("ABCDEFGHIJKLMNO")}, True)
        self.assert_validation("search_entries", {"query": "x", "limit": 50}, True)
        self.assert_validation("rename_library", {"name": " 主体 🙂 "}, True)
        self.assertEqual(
            {key: value for key, value in SCHEMAS["rename_library"]["properties"]["name"].items()
             if key != "description"},
            {key: value for key, value in SCHEMAS["bind_library"]["oneOf"][0]["properties"]["name"].items()
             if key != "description"},
        )

    def test_text_limits_are_unicode_code_points_not_bytes(self):
        create = {"action": "create", "entry_ip": "A-1", **ENTRY}
        update = {"action": "update", "entry_ip": "A-1"}
        for field, limit in (("belief", 1000), ("explanation", 6000), ("evidence_chain", 4000)):
            exact = "汉🙂" * (limit // 2)
            for base in (create, update):
                with self.subTest(field=field, action=base["action"]):
                    self.assert_validation("write_entry", base | {field: exact}, True)
                    self.assert_validation("write_entry", base | {field: exact + "界"}, False)
                    self.assert_validation("write_entry", base | {field: ""}, False)
                    self.assert_validation("write_entry", base | {field: " \t\n　"}, False)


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
