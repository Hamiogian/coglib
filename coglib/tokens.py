"""Strict addresses and the shared lexer for prose references."""

from dataclasses import dataclass
import json
import re

from .contract import error
from .errors import INVALID_ARGUMENT

_CONCEPT_IP = re.compile(r"[A-Z]+\Z")
_ENTRY_IP = re.compile(r"([A-Z]+)-([1-9][0-9]{0,8})\Z")
REFERENCE_PATTERN = re.compile(r"(?<![A-Za-z0-9_])@([A-Z]+-[1-9][0-9]*)(?![A-Za-z0-9_-])")
BARE_REFERENCE_PATTERN = re.compile(r"(?<![A-Za-z0-9_@])([A-Z]+-[1-9][0-9]*)(?![A-Za-z0-9_-])")


@dataclass(frozen=True, slots=True)
class RefSpan:
    start: int
    end: int
    target_ip: str


def validate_concept_ip(s: str) -> str:
    if not isinstance(s, str) or _CONCEPT_IP.match(s) is None:
        raise error(INVALID_ARGUMENT, field="concept_ip")
    return s


def validate_entry_ip(s: str) -> tuple[str, int]:
    match = _ENTRY_IP.match(s) if isinstance(s, str) else None
    if match is None:
        raise error(INVALID_ARGUMENT, field="entry_ip")
    return match[1], int(match[2])


def validate_non_blank_text(s: str, field: str, max_len: int | None = None) -> str:
    if not isinstance(s, str) or not s.strip():
        raise error(INVALID_ARGUMENT, field=field)
    if max_len is not None and len(s) > max_len:
        raise error(INVALID_ARGUMENT, field=field, max_length=max_len)
    return s


def extract_references(text: str) -> list[RefSpan]:
    return [RefSpan(match.start(), match.end(), match[1]) for match in REFERENCE_PATTERN.finditer(text)]


def extract_bare_mentions(text: str) -> list[RefSpan]:
    return [RefSpan(match.start(), match.end(), match[1]) for match in BARE_REFERENCE_PATTERN.finditer(text)]


def rewrite_references_single_pass(
    text: str, ip_map: dict[str, str], allowed_targets: set[str] | None = None
) -> tuple[str, dict[str, int]]:
    parts = []
    counts: dict[str, int] = {}
    end = 0
    for span in extract_references(text):
        old_ip = span.target_ip
        new_ip = ip_map.get(old_ip)
        if new_ip is None or old_ip == new_ip:
            continue
        if allowed_targets is not None and old_ip not in allowed_targets:
            continue
        parts.extend((text[end:span.start], "@" + new_ip))
        counts[old_ip] = counts.get(old_ip, 0) + 1
        end = span.end
    parts.append(text[end:])
    return "".join(parts), counts


def canonical_args_json(tool_name: str, args_without_request_id: dict) -> str:
    args = {key: value for key, value in args_without_request_id.items() if key != "request_id"}
    return json.dumps(
        {"tool": tool_name, "arguments": args},
        sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False,
    )
