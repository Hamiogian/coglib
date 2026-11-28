# coglib v2.1.0 — split tools and a contract the model can see (decided design)

Why: LoCoMo showed that hard rules never reached the model at the moment it wrote a call. Codex hides MCP
instructions and strips JSON-Schema constraints; our flattening of top-level oneOf (needed by Claude Code) made
write_entry advertise only `action` and `entry_ip` as required; the 10-entry cap appeared only in the guide; errors
did not say what to change. See docs/aui-as-delivered-v2.0.0.md and docs/backlog-after-locomo-v2.md (main working tree).

Principle: every hard rule must appear where every host delivers it at the moment of use: the tool name, the tool
description prose, the per-tool required list and property types/enums, rendered results, and error text. Never rely
on initialize_instructions or on schema keywords (maxLength, pattern) alone.

Version 2.1.0 (breaking tool surface). Storage format is unchanged: existing 2.0.0 library DBs must open with no
migration, no backup and no schema_version change (keep DB schema versioning independent of SERVER_VERSION).

## 1. Tool surface

`write_entry` and `manage_concept` are removed and replaced by one tool per action. Every new tool has a single flat
object schema (no oneOf/anyOf/allOf anywhere at the top level), `additionalProperties: false`, and an exact
`required` list. All keep optional `request_id` (same idempotency semantics, keyed by the new tool name).
Engine internals may keep their existing functions; map each new tool to the existing (tool, action) logic.

| New tool | Required | Optional | Replaces |
|---|---|---|---|
| create_entry | entry_ip, belief, confidence, explanation, evidence_chain | request_id | write_entry create |
| update_entry | entry_ip | belief, confidence, explanation, evidence_chain, request_id (at least one of the four content fields) | write_entry update |
| delete_entry | entry_ip | request_id | write_entry delete |
| ack_review | entry_ip | target_ip, request_id | write_entry ack_review |
| create_concept | concept_ip, name, understanding | request_id | manage_concept create |
| update_concept | concept_ip | name, understanding, request_id (at least one of name/understanding) | manage_concept update |
| readdress_concept | concept_ip, new_concept_ip | request_id | manage_concept readdress |
| delete_concept | concept_ip | cascade, request_id | manage_concept delete |
| move_entry | entry_ip, target_concept_ip | target_entry_number, request_id | manage_concept move_entry |
| differentiate_concept | concept_ip, new_concept_ip, name, understanding, entry_ips | entry_number_map, request_id | manage_concept differentiate |
| merge_concept | concept_ip, target_concept_ip | entry_number_map, request_id | manage_concept merge |

Unchanged tools: coglib_guide, list_libraries, bind_library, rename_library, view_index, query_concept, query_entry,
search_entries (only their texts that mention removed tools change). `bound_tools` lists the 11 new tools in the table
order above, after the existing read tools. `wire_input_schema` stays as a safety net but must be the identity for
every tool (add a test).

Property schemas keep the current constraints (lengths, patterns, enums, item limits) and property descriptions,
except that each length-limited property description must end with its limit in words, e.g. "Up to 1000 characters."
and each IP property description must state the rule (see 3).

## 2. Tool descriptions (use exactly; product language is English)

create_entry:
"Add a new belief to an existing concept. Required: entry_ip (a free address in that concept, e.g. METHOD-3), belief (up to 1000 characters), confidence (high, medium or low), explanation (up to 6000 characters) and evidence_chain (up to 4000 characters). A concept holds at most 10 live entries; view_index and query_concept show each concept's count as n/10. If the concept is full, fold the new belief into an existing entry with update_entry, or differentiate_concept part of it first. Write back as soon as your understanding changes (a reusable insight, a key decision, a pattern or counterexample, a real shift in confidence) rather than at the end of the task; logs and to-dos stay outside the library. The receipt shows the concept's capacity and related concepts, and <coglib:review_alert> while reviews remain."

update_entry:
"Revise an existing entry. Required: entry_ip, plus at least one of belief (up to 1000 characters), confidence (high, medium or low), explanation (up to 6000 characters) and evidence_chain (up to 4000 characters); fields you omit stay as they are. Prefer sharpening an existing belief over adding a near-duplicate. An actual change clears the entry's grey reviews and notifies its direct downstream entries; identical content changes nothing. To clear a black link in this entry, remove the dead @IP from its text."

delete_entry:
"Delete an entry. Required: entry_ip. Entries that reference it get black links; the receipt lists them. Remove the dead @IP from their text or delete them."

ack_review:
"Confirm that an entry still holds after an entry it references was revised, clearing grey reviews without changing its text. Required: entry_ip. Optional: target_ip to clear only the review raised by that referenced entry; omit it to clear all grey reviews on this entry. A black link cannot be acknowledged: remove the dead @IP or delete the entry."

create_concept:
"Create a concept: anything you have come to see as one thing and hold beliefs about together, concrete or abstract (the user you work with, this codebase, a specific bug, a method, a question). Required: concept_ip (uppercase letters A-Z only, no digits, underscores or hyphens, e.g. METHOD), name (up to 120 characters, any language) and understanding (up to 500 characters: what you take it to be as a whole, in a few sentences; specific facts belong in entries). A good concept is one you would want to recall as a whole. If you cannot state its understanding without listing sub-topics, it is too broad; if it would only ever hold one belief, that belief belongs in a broader concept."

update_concept:
"Revise a concept's name or understanding as your understanding deepens. Required: concept_ip, plus at least one of name (up to 120 characters) and understanding (up to 500 characters). Addresses and references are unaffected."

readdress_concept:
"Change only a concept's IP. Required: concept_ip and new_concept_ip (uppercase letters A-Z only). Its entries' addresses and every live @IP reference to them follow automatically."

delete_concept:
"Delete a concept. Required: concept_ip. Optional: cascade=true to delete a non-empty concept together with its entries; entries elsewhere that referenced them get black links. Its related-concept links are dropped, and the receipt lists them."

move_entry:
"Move one entry into another concept. Required: entry_ip and target_concept_ip. Optional: target_entry_number (omit to keep the current number). The target concept must have room (at most 10 live entries). Live @IP references follow automatically."

differentiate_concept:
"When part of a concept has become clear enough to stand on its own, move those entries into a new concept that stays linked to the source as a related concept. Required: concept_ip (the source), new_concept_ip (uppercase letters A-Z only), name (up to 120 characters), understanding (up to 500 characters) and entry_ips (1 to 10 entries of the source). Optional: entry_number_map. Differentiate by what you now understand, not by time, session or capacity; afterwards revise the source's understanding with update_concept to reflect what remains."

merge_concept:
"When you come to see two concepts as one, merge the source into the target: its entries move over and its related concepts carry over. Required: concept_ip (the source) and target_concept_ip. Optional: entry_number_map. The target must have room for every moved entry (at most 10 live entries). Afterwards revise the target's name and understanding with update_concept."

## 3. Errors the model can act on

The generic INVALID_ARGUMENT message becomes: "The arguments do not match this tool's contract; the details say what to change." Its details keep `field` and `reason`, with reasons phrased so the model can fix the call directly:
- missing required fields: field `arguments`, reason "missing required field(s): explanation, evidence_chain" (all missing names, in schema order).
- unexpected field: reason "unexpected field <name>; this tool accepts: <comma-separated property names>".
- too long: reason "<n> characters; the limit is <max>" (count Unicode code points, as the validator does now).
- empty/whitespace-only text: reason "must contain non-whitespace text".
- concept IP pattern: reason "must be uppercase letters A-Z only (no digits, underscores or hyphens), e.g. METHOD".
- entry IP pattern: reason "must be a concept IP, a hyphen and a number from 1, e.g. METHOD-3 (concept IP in uppercase letters A-Z only)".
- enum: reason "must be one of: high, medium, low" (the actual enum values).
- update_entry with no content field: field `arguments`, reason "give at least one of: belief, confidence, explanation, evidence_chain". update_concept likewise with "name, understanding".
- other keywords: keep the current reasons.
Human-readable pattern rules live server-side (e.g. a map keyed by the pattern string); do not add non-standard keywords to advertised schemas.

CONCEPT_FULL message becomes: "The concept already holds 10 live entries, the limit. Fold the new belief into an existing entry with update_entry, delete an entry that no longer holds, or, if part of the concept now stands on its own, differentiate_concept that part first." Details: concept_ip and entry_count.

ADDRESS_OCCUPIED gains detail `next_free_entry_ip` (smallest unused live number in that concept, ignoring black-locked numbers) when the concept is not full.

Every other error message that names a removed tool or action is updated to the new tool names.

## 4. Rendered results show capacity

- view_index expanded heading: `## A — 方法论 (2/10 entries)`; when full: `## A — 方法论 (10/10 entries, full)`.
  Folded line: `- B — 样本 (1/10): 样本库`. Empty-library text: "This library has no concepts yet. Create one with create_concept to start."
- query_concept heading: same `(n/10 entries)` / `(10/10 entries, full)` form.
- Receipts' focal concept lines: `concept A — Method (3/10 entries)` (add entry_count to the focal concept views returned by write tools; keep related lines as now).
- Receipt header uses the new tool name: `create_entry A-1 done (revision r5)`, `differentiate_concept done (revision r7)`.
- receipt_hints: differentiate → "{new_concept_ip} now stands on its own. Consider revising {concept_ip}'s understanding with update_concept to reflect what remains."; merge → "{concept_ip} is now part of {target_concept_ip}. Consider revising {target_concept_ip}'s name and understanding with update_concept to reflect the merged whole."; duplicate_concept_name → "Another concept already has this name. If they are the same concept, consider merge_concept."
- The cap value comes from one constant (10), not literals scattered in render code.

## 5. Single-source texts that mention the old tools

Update in contract.json (and the byte-identical docs/contract.json): initialize_instructions (only if it names old tools), guide_manual (rename every write_entry/manage_concept action to the new tool names and state the 10-entry cap and n/10 display once in section 5), attention_brief ("write it back with write_entry" → "write it back with create_entry or update_entry"), adapter_texts.rules_anchor (same replacement), example_tool_calls, example_write_result, epistemic_example, auto_rewrite_notice_example and any other example/notice using the old names. Do not rewrite other wording.

## 6. Out of scope

Harness plugins (next step), the LoCoMo bench, adapters' code (they only consume single-source texts), storage schema.

## 7. Acceptance

- Full unittest suite green (daemon tests run locally by Claude).
- New tests: no top-level oneOf/anyOf/allOf in any advertised schema and wire_input_schema is identity; exact required lists per tool; each INVALID_ARGUMENT reason format above; CONCEPT_FULL message and details; ADDRESS_OCCUPIED next_free_entry_ip; n/10 and full rendering in view_index, query_concept and receipts; a 2.0.0 library DB opens without migration or backup; removed tool names are rejected as unknown tools.
- After merge, a Codex delivery probe (as in docs/aui-as-delivered-v2.0.0.md) must report create_entry's five required fields and the 10-entry cap from the description.

## 8. Text ownership (overrides any wording instruction above)

All model-visible text is authored by Claude and is already in coglib/contract.json (and docs/contract.json):
tool and property descriptions, guide_manual, initialize_instructions, attention_brief, adapter_texts, error messages
(error_contract.codes), receipt_hints, epistemic_example, and the INVALID_ARGUMENT reason templates in
error_contract.invalid_argument_reasons. The implementer must NOT add, remove or reword any of these strings.
Code must read them from the contract (fill the {placeholders} in invalid_argument_reasons; an IP field failing either
its `pattern` or its `not` rule gets the concept/entry IP reason). The only new model-visible strings allowed in code are
the rendering formats in section 4, verbatim. If the code needs any other model-visible text, stop and list it instead
of writing it. Maintainer-only contract fields (confirmed_requirements, receipt_fields, example_tool_calls,
example_write_result, reference_notification_example, auto_rewrite_notice_example, rebind_pending_example) may be edited
only to rename removed tools/actions to the new tool names.
