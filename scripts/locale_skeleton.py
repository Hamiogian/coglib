#!/usr/bin/env python3
"""Fill or report on the Chinese contract overlay using the documented inventory."""

import argparse
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
ENGLISH = ROOT / "coglib" / "contract.json"
OVERLAY = ENGLISH.with_name("contract.zh.json")
MIRROR = ROOT / "docs" / OVERLAY.name
MISSING = object()


def inventory() -> list[str]:
    document = (ROOT / "docs" / "locale-keys.md").read_text(encoding="utf-8")
    keys = document.split("## Inventory\n", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"^- `([\w.]+)`$", keys, re.MULTILINE)


def value_at(document: dict, path: str, default=MISSING):
    for key in path.split("."):
        if not isinstance(document, dict) or key not in document:
            return default
        document = document[key]
    return document


def build_overlay(english: dict, current: dict, keys: list[str]) -> dict:
    overlay = {}
    for path in keys:
        value = value_at(current, path)
        if value is MISSING:
            value = value_at(english, path)
        parent = overlay
        *parents, key = path.split(".")
        for part in parents:
            parent = parent.setdefault(part, {})
        parent[key] = value
    return overlay


def character_count(value) -> int:
    if isinstance(value, dict):
        return sum(map(character_count, value.values()))
    if isinstance(value, list):
        return sum(map(character_count, value))
    return len(value) if isinstance(value, str) else 0


def report(english: dict, current: dict, keys: list[str]) -> None:
    statuses = {"missing": [], "still-identical-to-English": [], "translated": []}
    characters = 0
    for path in keys:
        base = value_at(english, path)
        value = value_at(current, path)
        status = "missing" if value is MISSING else "still-identical-to-English" if value == base else "translated"
        statuses[status].append(path)
        characters += character_count(base)

    for status, paths in statuses.items():
        for path in paths:
            print(f"{status}  {path}")
    print(f"Inventory keys  {len(keys)}")
    print(f"English characters  {characters}")
    for status, paths in statuses.items():
        print(f"{status}  {len(paths)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", action="store_true", help="Report translation coverage without writing files.")
    args = parser.parse_args()
    english = json.loads(ENGLISH.read_text(encoding="utf-8"))
    current = json.loads(OVERLAY.read_text(encoding="utf-8")) if OVERLAY.exists() else {}
    keys = inventory()
    if args.report:
        report(english, current, keys)
    else:
        body = json.dumps(build_overlay(english, current, keys), ensure_ascii=False, indent=2) + "\n"
        OVERLAY.write_text(body, encoding="utf-8")
        MIRROR.write_text(body, encoding="utf-8")


if __name__ == "__main__":
    main()
