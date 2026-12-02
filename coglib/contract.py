"""Load the wire contract and validate the schema vocabulary it uses."""

import copy
import json
import os
from pathlib import Path
import re

from .errors import CoglibError, INVALID_ARGUMENT, INVALID_CURSOR

_BUNDLED_CONTRACT = Path(__file__).resolve().with_name("contract.json")
_CONTRACT_PATH = _BUNDLED_CONTRACT if _BUNDLED_CONTRACT.exists() else (Path(__file__).resolve().parent.parent / "docs" / "contract.json")
LOCALE = os.environ.get("COGLIB_LOCALE", "en")
if LOCALE not in ("en", "zh"):
    raise ValueError(f"Unknown COGLIB_LOCALE {LOCALE!r}; expected 'en' or 'zh'.")


def _merge_overlay(base: dict, overlay: dict) -> dict:
    merged = base.copy()
    for key, value in overlay.items():
        original = base.get(key)
        merged[key] = _merge_overlay(original, value) if isinstance(original, dict) and isinstance(value, dict) else value
    return merged


with _CONTRACT_PATH.open(encoding="utf-8") as source:
    _CONTRACT = json.load(source)
if LOCALE == "zh":
    with _CONTRACT_PATH.with_name("contract.zh.json").open(encoding="utf-8") as source:
        _CONTRACT = _merge_overlay(_CONTRACT, json.load(source))

SERVER_NAME = _CONTRACT["server_name"]
SERVER_VERSION = _CONTRACT["version"]
INITIALIZE_INSTRUCTIONS = _CONTRACT["initialize_instructions"]
GUIDE_MANUAL = _CONTRACT["guide_manual"]
RENDER_TEXTS = _CONTRACT["render_texts"]
STRICTLY_READONLY_TOOLS = frozenset(_CONTRACT["strictly_readonly_tools"])
CONTENT_READ_TOOLS = frozenset(_CONTRACT["content_read_tools"])
UNBOUND_TOOLS = frozenset(_CONTRACT["unbound_tools"])
BOUND_TOOLS = frozenset(_CONTRACT["bound_tools"])
ERROR_CODES = _CONTRACT["error_contract"]["codes"]
INVALID_ARGUMENT_REASONS = _CONTRACT["error_contract"]["invalid_argument_reasons"]
STORAGE_ERROR_REASONS = _CONTRACT["error_contract"]["storage_error_reasons"]
RPC_ERRORS = _CONTRACT["error_contract"]["rpc_errors"]
REQUIREMENTS = _CONTRACT["confirmed_requirements"]
BOARD_TEXTS = _CONTRACT["board_texts"]
DEFAULT_DIARY_THRESHOLDS = {
    key: REQUIREMENTS["boards"][key + "_default"] for key in ("trigger_bytes", "buffer_bytes", "fallback_bytes")
}
CONCEPT_CAPACITY = REQUIREMENTS["capacity_per_concept"]

RETAINED_FIELDS_NOTICE = _CONTRACT["reference_notification_example"]["retained_fields_notice"]
AUTO_REWRITE_NOTICE = _CONTRACT["auto_rewrite_notice_example"]["auto_rewrite_notice"]
PENDING_APPROVAL_MESSAGE = _CONTRACT["rebind_pending_example"]["message"]
DUPLICATE_NAME_WARNING = _CONTRACT["duplicate_name_warning"]
RECEIPT_HINTS = _CONTRACT["receipt_hints"]
ATTENTION_BRIEF = _CONTRACT["attention_brief"]
ATTENTION_USAGE = _CONTRACT["attention_usage"]
ADAPTER_TEXTS = _CONTRACT["adapter_texts"]
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in _CONTRACT["tools"]}
_JSON_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}
_PATTERN_REASONS = {
    r"\S": "blank",
    r"^[A-Z]+$": "concept_ip_pattern",
    REQUIREMENTS["entry_numbering"]["entry_ip_pattern"]: "entry_ip_pattern",
}
_UPDATE_FIELDS = {
    "update_entry": ("belief", "confidence", "explanation", "evidence_chain"),
    "update_concept": ("name", "understanding"),
}


_TOP_LEVEL_COMBINATORS = ("oneOf", "anyOf", "allOf")


def wire_input_schema(schema: dict) -> dict:
    """Schema advertised via tools/list.

    Some MCP clients (e.g. Claude Code / the Anthropic API) reject tools whose
    inputSchema has oneOf/anyOf/allOf at the top level and silently drop them.
    Keep flattening as a fallback for authored schemas that still have branches.
    """
    branches = [branch for key in _TOP_LEVEL_COMBINATORS for branch in schema.get(key, ())]
    if not branches:
        return schema
    flat = {key: value for key, value in schema.items() if key not in _TOP_LEVEL_COMBINATORS}
    properties = dict(flat.get("properties", {}))
    for branch in branches:
        for name, prop in branch.get("properties", {}).items():
            if prop and name not in properties:
                properties[name] = prop
    flat["properties"] = properties
    if "required" not in flat:
        common = None
        for branch in branches:
            names = set(branch.get("required", ()))
            common = names if common is None else common & names
        flat["required"] = sorted(common or ())
    flat.setdefault("additionalProperties", False)
    return flat


TOOLS = [
    {**tool, "inputSchema": wire_input_schema(tool["inputSchema"])} if tool["name"] == "bind_library" else tool
    for tool in _CONTRACT["tools"]
]


def tool_schemas() -> list[dict]:
    return [
        {"name": tool["name"], "description": tool["description"], "inputSchema": wire_input_schema(tool["inputSchema"])}
        for tool in TOOLS
    ]


def build_attention_brief(library_id: str, library_name: str | None) -> str:
    """Fill the single-source attention brief that harness adapters inject."""
    return ATTENTION_BRIEF.format(library_name=library_name or library_id, library_id=library_id,
                                  attention_usage=ATTENTION_USAGE)


def build_system_section(library_id: str, library_name: str | None) -> str:
    """Fill the single-source system-level section that harness plugins place after a library is bound."""
    return ADAPTER_TEXTS["system_section"].format(
        library_name=library_name or library_id, library_id=library_id,
        attention_brief=build_attention_brief(library_id, library_name), contract_card=ADAPTER_TEXTS["contract_card"],
        renew=ADAPTER_TEXTS["renew"].format(library_id=library_id),
    )


def build_standing_section() -> str:
    return ADAPTER_TEXTS["standing_section"].format(attention_usage=ATTENTION_USAGE, **ADAPTER_TEXTS)


def build_guide_payload() -> dict:
    return {
        "server_name": SERVER_NAME,
        "version": SERVER_VERSION,
        "initialize_instructions": INITIALIZE_INSTRUCTIONS,
        "guide_manual": GUIDE_MANUAL,
        "epistemic_example": copy.deepcopy(_CONTRACT["epistemic_example"]),
    }


def error(code: str, **details) -> CoglibError:
    return CoglibError(code, ERROR_CODES[code].format(**details), details)


def format_kb(n: int) -> str:
    # A small but non-empty page reads as 0.1 KB rather than 0.0 KB.
    return BOARD_TEXTS["size_kb"].format(size=max(n / 1024, 0.1 if n else 0))


def validate_diary_thresholds(trigger_bytes: int | None = None, buffer_bytes: int | None = None,
                             fallback_bytes: int | None = None) -> None:
    for field, value in (("fallback_bytes", fallback_bytes), ("buffer_bytes", buffer_bytes),
                         ("trigger_bytes", trigger_bytes)):
        if value is None:
            raise error(INVALID_ARGUMENT, field=field, reason=INVALID_ARGUMENT_REASONS["missing"].format(fields=field))
        if type(value) is not int:
            raise error(INVALID_ARGUMENT, field=field)
        minimum = fallback_bytes + 1 if field == "trigger_bytes" else 1
        if value < minimum:
            raise error(INVALID_ARGUMENT, field=field, reason=INVALID_ARGUMENT_REASONS["below_minimum"].format(
                minimum=minimum,
            ))


def _schema_problem(value, schema: dict, path: str) -> tuple[str, str] | None:
    expected = schema.get("type")
    if expected is not None and type(value) is not _JSON_TYPES[expected]:
        return path, INVALID_ARGUMENT_REASONS["expected_type"].format(expected=expected)
    if "const" in schema and value != schema["const"]:
        return path, INVALID_ARGUMENT_REASONS["unexpected_value"]
    if "enum" in schema and value not in schema["enum"]:
        return path, INVALID_ARGUMENT_REASONS["enum"].format(values=", ".join(schema["enum"]))
    if isinstance(value, str):
        length = len(value)
        if length > (limit := schema.get("maxLength", length)):
            return path, INVALID_ARGUMENT_REASONS["too_long"].format(length=length, limit=limit)
        if (pattern := schema.get("pattern")) is not None and re.search(pattern, value) is None:
            reason = _PATTERN_REASONS.get(pattern)
            return path, INVALID_ARGUMENT_REASONS[reason or "required_pattern"]
        if length < schema.get("minLength", 0):
            return path, INVALID_ARGUMENT_REASONS["string_length"]
    if type(value) is int and value < (minimum := schema.get("minimum", value)):
        return path, INVALID_ARGUMENT_REASONS["below_minimum"].format(minimum=minimum)
    if type(value) is int and value > schema.get("maximum", value):
        return path, INVALID_ARGUMENT_REASONS["integer_range"]
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            return path, INVALID_ARGUMENT_REASONS["item_count"]
        for index, item in enumerate(value):
            if problem := _schema_problem(item, schema.get("items", {}), f"{path}[{index}]"):
                return problem
        # The contract uses uniqueItems only for arrays of strings.
        if schema.get("uniqueItems") and len(set(value)) != len(value):
            return path, INVALID_ARGUMENT_REASONS["unique_items"]
    if isinstance(value, dict):
        if missing := [name for name in schema.get("required", ()) if name not in value]:
            fields = ", ".join(missing)
            if schema is _SCHEMAS["create_entry"]:
                return path, INVALID_ARGUMENT_REASONS["missing_with_example"].format(
                    fields=fields, example=json.dumps(_CONTRACT["epistemic_example"]["arguments"], ensure_ascii=False),
                )
            return path, INVALID_ARGUMENT_REASONS["missing"].format(fields=fields)
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", {})
        for name, item in value.items():
            field = f"{path}.{name}"
            if type(name) is not str:
                return field, INVALID_ARGUMENT_REASONS["property_name_type"]
            if problem := _schema_problem(name, schema.get("propertyNames", {}), field):
                return problem
            item_schema = properties.get(name, additional)
            if item_schema is False:
                return field, INVALID_ARGUMENT_REASONS["unexpected"].format(
                    field=name, accepted=", ".join(properties),
                )
            if problem := _schema_problem(item, item_schema, field):
                return problem
    if "not" in schema and _schema_problem(value, schema["not"], path) is None:
        reason = _PATTERN_REASONS.get(schema.get("pattern"))
        return path, INVALID_ARGUMENT_REASONS[reason or "forbidden_value"]
    if "anyOf" in schema and all(_schema_problem(value, branch, path) for branch in schema["anyOf"]):
        return path, INVALID_ARGUMENT_REASONS["allowed_fields"]
    if "oneOf" in schema:
        matches = sum(_schema_problem(value, branch, path) is None for branch in schema["oneOf"])
        if matches != 1:
            return path, INVALID_ARGUMENT_REASONS["argument_combination"]
    return None


def validate_tool_args(tool_name: str, args: dict) -> dict:
    """Validate supplied arguments without inserting defaults or altering values."""
    if not isinstance(tool_name, str) or tool_name not in _SCHEMAS:
        raise error(INVALID_ARGUMENT, field="tool", reason=INVALID_ARGUMENT_REASONS["unknown_tool"])
    schema = _SCHEMAS[tool_name]
    if tool_name == "bind_library" and type(args) is dict:
        create, continue_library = schema["oneOf"]
        schema = continue_library if "library_id" in args or "reason" in args else create
    if tool_name == "view_index" and type(args) is dict and "cursor" in args and "expanded_concepts" in args:
        raise error(INVALID_ARGUMENT, field="arguments.cursor", reason=INVALID_ARGUMENT_REASONS["cursor_alone"].format())
    if problem := _schema_problem(args, schema, "arguments"):
        field, reason = problem
        if field == "arguments.cursor":
            cursor = args.get("cursor")
            if type(cursor) is str and re.search(r"\S", cursor) is None:
                raise error(INVALID_CURSOR)
        raise error(INVALID_ARGUMENT, field=field, reason=reason)
    if tool_name == "view_index" and type(args) is dict and "part" in args and "cursor" not in args:
        raise error(INVALID_ARGUMENT, field="arguments.part",
                    reason=INVALID_ARGUMENT_REASONS["part_requires_cursor"].format())
    if (fields := _UPDATE_FIELDS.get(tool_name)) and not args.keys() & fields:
        raise error(INVALID_ARGUMENT, field="arguments", reason=INVALID_ARGUMENT_REASONS[f"{tool_name}_empty"])
    return args


validate_arguments = validate_tool_args
