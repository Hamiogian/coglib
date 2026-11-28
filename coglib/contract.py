"""Load the wire contract and validate the schema vocabulary it uses."""

import copy
import json
from pathlib import Path
import re

from .errors import CoglibError, INVALID_ARGUMENT

_BUNDLED_CONTRACT = Path(__file__).resolve().with_name("contract.json")
_CONTRACT_PATH = _BUNDLED_CONTRACT if _BUNDLED_CONTRACT.exists() else (Path(__file__).resolve().parent.parent / "docs" / "contract.json")
with _CONTRACT_PATH.open(encoding="utf-8") as source:
    _CONTRACT = json.load(source)

SERVER_NAME = _CONTRACT["server_name"]
SERVER_VERSION = _CONTRACT["version"]
INITIALIZE_INSTRUCTIONS = _CONTRACT["initialize_instructions"]
GUIDE_MANUAL = _CONTRACT["guide_manual"]
TOOLS = _CONTRACT["tools"]
STRICTLY_READONLY_TOOLS = frozenset(_CONTRACT["strictly_readonly_tools"])
CONTENT_READ_TOOLS = frozenset(_CONTRACT["content_read_tools"])
UNBOUND_TOOLS = frozenset(_CONTRACT["unbound_tools"])
BOUND_TOOLS = frozenset(_CONTRACT["bound_tools"])
ERROR_CODES = _CONTRACT["error_contract"]["codes"]
REQUIREMENTS = _CONTRACT["confirmed_requirements"]

RETAINED_FIELDS_NOTICE = _CONTRACT["reference_notification_example"]["retained_fields_notice"]
AUTO_REWRITE_NOTICE = _CONTRACT["auto_rewrite_notice_example"]["auto_rewrite_notice"]
PENDING_APPROVAL_MESSAGE = _CONTRACT["rebind_pending_example"]["message"]
DUPLICATE_NAME_WARNING = _CONTRACT["duplicate_name_warning"]
RECEIPT_HINTS = _CONTRACT["receipt_hints"]
ATTENTION_BRIEF = _CONTRACT["attention_brief"]
ADAPTER_TEXTS = _CONTRACT["adapter_texts"]
_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOLS}
_JSON_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}


_TOP_LEVEL_COMBINATORS = ("oneOf", "anyOf", "allOf")


def wire_input_schema(schema: dict) -> dict:
    """Schema advertised via tools/list.

    Some MCP clients (e.g. Claude Code / the Anthropic API) reject tools whose
    inputSchema has oneOf/anyOf/allOf at the top level and silently drop them.
    We advertise a flattened object schema instead; the strict contract schema
    (with its branches) is still enforced server-side by validate_tool_args.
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


def build_attention_brief(library_id: str, library_name: str | None) -> str:
    """Fill the single-source attention brief that harness adapters inject."""
    name = library_name if library_name else library_id
    return ATTENTION_BRIEF.replace("{library_name}", name).replace("{library_id}", library_id)


def build_guide_payload() -> dict:
    return {
        "server_name": SERVER_NAME,
        "version": SERVER_VERSION,
        "initialize_instructions": INITIALIZE_INSTRUCTIONS,
        "guide_manual": GUIDE_MANUAL,
        "epistemic_example": copy.deepcopy(_CONTRACT["epistemic_example"]),
    }


def error(code: str, **details) -> CoglibError:
    return CoglibError(code, ERROR_CODES[code], details)


def _schema_problem(value, schema: dict, path: str) -> tuple[str, str] | None:
    expected = schema.get("type")
    if expected is not None and type(value) is not _JSON_TYPES[expected]:
        return path, f"expected {expected}"
    if ("const" in schema and value != schema["const"]) or (
        "enum" in schema and value not in schema["enum"]
    ):
        return path, "unexpected value"
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", len(value)):
            return path, "string length outside permitted range"
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            return path, "string does not match required pattern"
    if type(value) is int and not schema.get("minimum", value) <= value <= schema.get("maximum", value):
        return path, "integer outside permitted range"
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", len(value)):
            return path, "item count outside permitted range"
        for index, item in enumerate(value):
            if problem := _schema_problem(item, schema.get("items", {}), f"{path}[{index}]"):
                return problem
        # The contract uses uniqueItems only for arrays of strings.
        if schema.get("uniqueItems") and len(set(value)) != len(value):
            return path, "items must be unique"
    if isinstance(value, dict):
        for name in schema.get("required", ()):
            if name not in value:
                return f"{path}.{name}", "required field is missing"
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", {})
        for name, item in value.items():
            field = f"{path}.{name}"
            if type(name) is not str:
                return field, "property name must be a string"
            if problem := _schema_problem(name, schema.get("propertyNames", {}), field):
                return problem
            item_schema = properties.get(name, additional)
            if item_schema is False:
                return field, "unexpected field"
            if problem := _schema_problem(item, item_schema, field):
                return problem
    if "not" in schema and _schema_problem(value, schema["not"], path) is None:
        return path, "forbidden value"
    if "anyOf" in schema and all(_schema_problem(value, branch, path) for branch in schema["anyOf"]):
        return path, "at least one allowed set of fields is required"
    if "oneOf" in schema:
        matches = sum(_schema_problem(value, branch, path) is None for branch in schema["oneOf"])
        if matches != 1:
            return path, "expected exactly one allowed argument combination"
    return None


def validate_tool_args(tool_name: str, args: dict) -> dict:
    """Validate supplied arguments without inserting defaults or altering values."""
    if not isinstance(tool_name, str) or tool_name not in _SCHEMAS:
        raise error(INVALID_ARGUMENT, field="tool", reason="unknown tool")
    if problem := _schema_problem(args, _SCHEMAS[tool_name], "arguments"):
        field, reason = problem
        raise error(INVALID_ARGUMENT, field=field, reason=reason)
    return args


validate_arguments = validate_tool_args
