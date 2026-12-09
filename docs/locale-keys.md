# Model-visible contract keys

Set `COGLIB_LOCALE=zh` before starting the MCP front end, daemon, or admin CLI. Each process loads its
locale at startup. `coglib-admin status` reports the running daemon's locale, or the CLI locale when
the daemon is stopped. `coglib-admin tool-schemas` prints the active tool descriptions and wire schemas.

Edit `coglib/contract.zh.json` and run `python3 scripts/locale_skeleton.py` to fill missing inventory
keys with their English values and refresh the byte-identical copy in `docs/`. `--report` classifies
each key by its current value and counts Unicode code points in English string values, including the
strings within the tools array.

The `tools` array is one inventory key because an overlay replaces the whole array. Keep the tool
order, names, schema structure and validation values intact. Translate the tool and argument
descriptions. The bind schema retains its authored branches for validation and flattens them on
the wire. Keep format fields such as `{library_id}` and `{size:.1f}`, along with the protocol
identifiers, tool names and addresses in the surrounding text.

## Inventory

MCP instructions, tools/list and guide.

- `initialize_instructions`
- `tools`
- `guide_manual`
- `epistemic_example.context`
- `epistemic_example.arguments.belief`
- `epistemic_example.arguments.explanation`
- `epistemic_example.arguments.evidence_chain`

Attention brief, system section, standing section and adapter hooks.

- `attention_brief`
- `attention_usage`
- `adapter_texts.rules_anchor`
- `adapter_texts.precompact`
- `adapter_texts.contract_card`
- `adapter_texts.renew`
- `adapter_texts.system_section`
- `adapter_texts.standing_identity`
- `adapter_texts.standing_renew`
- `adapter_texts.standing_section`
- `adapter_texts.context_budget`
- `adapter_texts.context_budget_stop`
- `adapter_texts.compaction_recovery`

Views, notifications and receipts.

- `render_texts.related_concepts`
- `render_texts.review_black`
- `render_texts.review_black_multiple`
- `render_texts.review_grey`
- `render_texts.review_grey_multiple`
- `render_texts.reviews_elsewhere`
- `render_texts.error_heading`
- `render_texts.conflicts_heading`
- `render_texts.concept_wide_black_lock`
- `render_texts.conflict`
- `render_texts.rewrite_violations_heading`
- `render_texts.rewrite_violation`
- `render_texts.understanding`
- `render_texts.pending_review_suffix`
- `render_texts.unnamed_library`
- `render_texts.index_heading`
- `render_texts.index_empty`
- `render_texts.folded_concepts_heading`
- `render_texts.concept_line`
- `render_texts.belief`
- `render_texts.explanation_heading`
- `render_texts.evidence_chain_heading`
- `render_texts.references_heading`
- `render_texts.broken_reference_suffix`
- `render_texts.depends_on`
- `render_texts.referenced_by`
- `render_texts.search_hit`
- `render_texts.search_fragment`
- `render_texts.search_concepts_heading`
- `render_texts.search_next_page`
- `render_texts.guide_heading`
- `render_texts.guide_example`
- `render_texts.libraries_empty`
- `render_texts.libraries_heading`
- `render_texts.library_bound_online`
- `render_texts.library_bound_offline`
- `render_texts.library_unbound`
- `render_texts.library_row`
- `render_texts.duplicate_library_note`
- `render_texts.bind_bound`
- `render_texts.bind_pending`
- `render_texts.bind_request_id`
- `render_texts.rename_library`
- `render_texts.affected_entries_heading`
- `render_texts.affected_entry`
- `render_texts.write_done`
- `render_texts.near_limit`
- `render_texts.receipt_references`
- `render_texts.kept_fields`
- `render_texts.receipt_addresses`
- `render_texts.rewrite_references_heading`
- `render_texts.lost_related_concepts`
- `render_texts.duplicate_concept_names`
- `render_texts.receipt_hint`
- `render_texts.no_reviews`
- `render_texts.no_beliefs`
- `render_texts.still_one_thing`
- `render_texts.index_heading_counts`
- `render_texts.search_empty`
- `render_texts.relate_concepts_receipt`
- `render_texts.unrelate_concepts_receipt`
- `render_texts.receipt_consolidated`
- `render_texts.unlinked_mentions_hint`
- `render_texts.missing_mentions_hint`
- `render_texts.many_relations`
- `render_texts.review_grey_group_heading`
- `render_texts.review_upstream_belief`
- `render_texts.review_black_group_heading`
- `render_texts.review_downstream_entry`
- `render_texts.review_field_explanation`
- `render_texts.review_field_evidence_chain`
- `render_texts.review_citation_excerpt`
- `render_texts.review_group_more`
- `render_texts.review_grey_guidance`
- `render_texts.review_black_guidance`
- `render_texts.review_reaffirmed`
- `board_texts.size_kb`
- `board_texts.index_goal`
- `board_texts.index_goal_empty`
- `board_texts.index_diary_heading`
- `board_texts.index_diary_continued`
- `board_texts.index_diary_empty`
- `board_texts.index_concept_continued`
- `board_texts.index_part_more`
- `board_texts.index_parts_more`
- `board_texts.absorb_invitation`
- `board_texts.absorb_now`
- `board_texts.ready_to_close`
- `board_texts.read_diary_open`
- `board_texts.read_diary_close`
- `board_texts.read_diary_more`
- `board_texts.write_diary_receipt`
- `board_texts.edit_diary_receipt`
- `board_texts.close_diary_receipt`
- `board_texts.set_goal_receipt`
- `board_texts.index_focus`
- `board_texts.index_focus_empty`
- `board_texts.set_focus_receipt`
- `board_texts.set_focus_cleared_receipt`
- `receipt_hints.retained_field`
- `receipt_hints.retained_fields`
- `receipt_hints.differentiate`
- `receipt_hints.merge`
- `receipt_hints.duplicate_concept_name`
- `reference_notification_example.retained_fields_notice`
- `auto_rewrite_notice_example.auto_rewrite_notice`
- `rebind_pending_example.message`
- `duplicate_name_warning`

Tool and JSON-RPC errors.

- `error_contract.codes.INVALID_ARGUMENT`
- `error_contract.codes.BINDING_REQUIRED`
- `error_contract.codes.SESSION_ALREADY_BOUND`
- `error_contract.codes.SESSION_REBOUND`
- `error_contract.codes.LIBRARY_NOT_FOUND`
- `error_contract.codes.BIND_APPROVAL_DENIED`
- `error_contract.codes.APPROVAL_EXPIRED`
- `error_contract.codes.CONCEPT_NOT_FOUND`
- `error_contract.codes.ENTRY_NOT_FOUND`
- `error_contract.codes.CONCEPT_EXISTS`
- `error_contract.codes.CONCEPT_FULL`
- `error_contract.codes.CONCEPT_NOT_EMPTY`
- `error_contract.codes.ADDRESS_OCCUPIED`
- `error_contract.codes.BLACK_IP_LOCKED`
- `error_contract.codes.REFERENCE_NOT_FOUND`
- `error_contract.codes.SELF_REFERENCE`
- `error_contract.codes.REVIEW_NOT_FOUND`
- `error_contract.codes.CANNOT_ACK_BLACK_LINK`
- `error_contract.codes.INVALID_RELOCATION`
- `error_contract.codes.RELOCATION_CONFLICT`
- `error_contract.codes.REWRITE_EXCEEDS_LIMIT`
- `error_contract.codes.IDEMPOTENCY_CONFLICT`
- `error_contract.codes.INVALID_CURSOR`
- `error_contract.codes.STALE_CURSOR`
- `error_contract.codes.STORAGE_ERROR`
- `error_contract.codes.DIARY_TEXT_NOT_FOUND`
- `error_contract.codes.DIARY_TEXT_AMBIGUOUS`
- `error_contract.codes.DIARY_EMPTY`
- `error_contract.codes.DIARY_FULL`
- `error_contract.codes.DIARY_NOT_ABSORBED`
- `error_contract.codes.CONCEPTS_ALREADY_RELATED`
- `error_contract.codes.CONCEPTS_NOT_RELATED`
- `error_contract.codes.SAME_CONCEPT`
- `error_contract.codes.READ_BEFORE_UPDATE`
- `error_contract.codes.READ_BEFORE_CONSOLIDATE`
- `error_contract.codes.READ_BEFORE_ACK`
- `error_contract.invalid_argument_reasons.expected_type`
- `error_contract.invalid_argument_reasons.unexpected_value`
- `error_contract.invalid_argument_reasons.required_pattern`
- `error_contract.invalid_argument_reasons.string_length`
- `error_contract.invalid_argument_reasons.integer_range`
- `error_contract.invalid_argument_reasons.item_count`
- `error_contract.invalid_argument_reasons.unique_items`
- `error_contract.invalid_argument_reasons.property_name_type`
- `error_contract.invalid_argument_reasons.forbidden_value`
- `error_contract.invalid_argument_reasons.allowed_fields`
- `error_contract.invalid_argument_reasons.argument_combination`
- `error_contract.invalid_argument_reasons.unknown_tool`
- `error_contract.invalid_argument_reasons.missing`
- `error_contract.invalid_argument_reasons.unexpected`
- `error_contract.invalid_argument_reasons.too_long`
- `error_contract.invalid_argument_reasons.blank`
- `error_contract.invalid_argument_reasons.concept_ip_pattern`
- `error_contract.invalid_argument_reasons.entry_ip_pattern`
- `error_contract.invalid_argument_reasons.enum`
- `error_contract.invalid_argument_reasons.update_entry_empty`
- `error_contract.invalid_argument_reasons.update_concept_empty`
- `error_contract.invalid_argument_reasons.below_minimum`
- `error_contract.invalid_argument_reasons.from_line_out_of_range`
- `error_contract.invalid_argument_reasons.cursor_alone`
- `error_contract.invalid_argument_reasons.part_requires_cursor`
- `error_contract.invalid_argument_reasons.part_out_of_range`
- `error_contract.invalid_argument_reasons.missing_with_example`
- `error_contract.invalid_argument_reasons.consolidate_same_concept`
- `error_contract.invalid_argument_reasons.consolidate_target_concept`
- `error_contract.storage_error_reasons.stdin_closed`
- `error_contract.storage_error_reasons.unsafe_runtime_directory`
- `error_contract.storage_error_reasons.connection_interrupted`
- `error_contract.storage_error_reasons.peer_uid`
- `error_contract.storage_error_reasons.connection`
- `error_contract.storage_error_reasons.daemon_exit`
- `error_contract.storage_error_reasons.startup_timeout`
- `error_contract.storage_error_reasons.daemon_stopping`
- `error_contract.storage_error_reasons.delete_journaling`
- `error_contract.storage_error_reasons.checkpoint_database`
- `error_contract.rpc_errors.invalid_request`
- `error_contract.rpc_errors.invalid_params`
- `error_contract.rpc_errors.method_not_found`
- `error_contract.rpc_errors.parse_error`

## Exclusions

- `document_type` identifies the contract document.
- `status` records the contract document status.
- `version` is the server version identifier used in initialize and guide.
- `server_name` is the fixed server identifier used in initialize and the guide payload.
- `design_document` points to a design record.
- `confirmed_requirements` documents design and defines behavioral settings such as numeric limits and validation patterns.
- `unbound_tools` classifies tool identifiers for session handling.
- `bound_tools` classifies tool identifiers for session handling.
- `strictly_readonly_tools` selects the fixed MCP read-only annotations.
- `content_read_tools` classifies tool identifiers by content access.
- `tools[].annotations` travels with the replacement array as authored metadata. MCP derives its annotations from `strictly_readonly_tools`.
- `tools[].inputSchema` validation values are machine-readable. The bind branch wrappers are consumed by validation and wire flattening.
- `adapter_texts.resume` is unused. Resume hooks emit the assembled system section.
- `receipt_fields` describes result shapes for readers of the contract.
- `error_contract.isError` documents the fixed MCP error flag.
- `error_contract.payload` illustrates the structure of an error.
- `error_contract.payload_location` documents where callers can find errors.
- `error_contract.details_rule` describes the shape of error details.
- `error_contract.code_details` documents error detail fields.
- `example_tool_calls` is a contract reference for readers.
- `example_write_result` is a contract reference for readers.
- The other fields under `reference_notification_example` illustrate a write receipt.
- The other fields under `auto_rewrite_notice_example` illustrate a relocation receipt.
- The other fields under `rebind_pending_example` illustrate a pending takeover result.
- `epistemic_example.tool`, `epistemic_example.arguments.entry_ip` and `epistemic_example.arguments.confidence` are fixed tool, address and enum values used in the guide example.
- `rename_library_example` is a contract reference for readers.
- `render_texts.still_one_thing_from` is the numeric threshold for a receipt hint.
- `render_texts.many_relations_from` is the numeric threshold for the hub-relation receipt hint.

## Strings moved from Python

Original locations refer to the branch base at `73ef50b`. The bind receipt patterns in
`coglib/adapter.py` now use the same templates as the renderer.

| Original location in `coglib/` | Contract key |
| --- | --- |
| `render.py:17` | `render_texts.related_concepts` |
| `render.py:39–44` | `render_texts.review_black` |
| `render.py:39–44` | `render_texts.review_black_multiple` |
| `render.py:39–49` | `render_texts.review_grey` |
| `render.py:39–49` | `render_texts.review_grey_multiple` |
| `render.py:87` | `render_texts.reviews_elsewhere` |
| `render.py:98` | `render_texts.error_heading` |
| `render.py:101` | `render_texts.conflicts_heading` |
| `render.py:103` | `render_texts.concept_wide_black_lock` |
| `render.py:104` | `render_texts.conflict` |
| `render.py:106` | `render_texts.rewrite_violations_heading` |
| `render.py:109` | `render_texts.rewrite_violation` |
| `render.py:128` | `render_texts.understanding` |
| `render.py:137` | `render_texts.pending_review_suffix` |
| `render.py:145, 392, 419` | `render_texts.unnamed_library` |
| `render.py:184` | `render_texts.index_heading` |
| `render.py:210` | `render_texts.index_empty` |
| `render.py:222` | `render_texts.folded_concepts_heading` |
| `render.py:284` | `render_texts.concept_line` |
| `render.py:314, 353` | `render_texts.belief` |
| `render.py:316` | `render_texts.explanation_heading` |
| `render.py:319` | `render_texts.evidence_chain_heading` |
| `render.py:325` | `render_texts.references_heading` |
| `render.py:329` | `render_texts.broken_reference_suffix` |
| `render.py:331` | `render_texts.depends_on` |
| `render.py:334` | `render_texts.referenced_by` |
| `render.py:352` | `render_texts.search_hit` |
| `render.py:355` | `render_texts.search_fragment` |
| `render.py:357` | `render_texts.search_concepts_heading` |
| `render.py:362` | `render_texts.search_next_page` |
| `render.py:371` | `render_texts.guide_heading` |
| `render.py:376` | `render_texts.guide_example` |
| `render.py:383` | `render_texts.libraries_empty` |
| `render.py:384` | `render_texts.libraries_heading` |
| `render.py:387` | `render_texts.library_bound_online` |
| `render.py:389` | `render_texts.library_bound_offline` |
| `render.py:391` | `render_texts.library_unbound` |
| `render.py:393` | `render_texts.library_row` |
| `render.py:400` | `render_texts.duplicate_library_note` |
| `render.py:405–407` | `render_texts.bind_bound` |
| `render.py:405, 410` | `render_texts.bind_pending` |
| `render.py:411` | `render_texts.bind_request_id` |
| `render.py:420` | `render_texts.rename_library` |
| `render.py:430` | `render_texts.affected_entries_heading` |
| `render.py:425, 432` | `render_texts.affected_entry` |
| `render.py:436, 465` | `render_texts.write_done` |
| `render.py:449` | `render_texts.near_limit` |
| `render.py:452` | `render_texts.receipt_references` |
| `render.py:455` | `render_texts.kept_fields` |
| `render.py:468` | `render_texts.receipt_addresses` |
| `render.py:470` | `render_texts.rewrite_references_heading` |
| `render.py:481` | `render_texts.lost_related_concepts` |
| `render.py:483` | `render_texts.duplicate_concept_names` |
| `render.py:486` | `render_texts.receipt_hint` |
| `render.py:491` | `render_texts.no_reviews` |
| `engine.py:690–692` | `receipt_hints.retained_field` |
| `engine.py:690–692` | `receipt_hints.retained_fields` |
| `contract.py:125` | `board_texts.size_kb` |
| `contract.py:146` | `error_contract.invalid_argument_reasons.expected_type` |
| `contract.py:148` | `error_contract.invalid_argument_reasons.unexpected_value` |
| `contract.py:157` | `error_contract.invalid_argument_reasons.required_pattern` |
| `contract.py:159` | `error_contract.invalid_argument_reasons.string_length` |
| `contract.py:163` | `error_contract.invalid_argument_reasons.integer_range` |
| `contract.py:166` | `error_contract.invalid_argument_reasons.item_count` |
| `contract.py:172` | `error_contract.invalid_argument_reasons.unique_items` |
| `contract.py:186` | `error_contract.invalid_argument_reasons.property_name_type` |
| `contract.py:198` | `error_contract.invalid_argument_reasons.forbidden_value` |
| `contract.py:200` | `error_contract.invalid_argument_reasons.allowed_fields` |
| `contract.py:204` | `error_contract.invalid_argument_reasons.argument_combination` |
| `contract.py:211` | `error_contract.invalid_argument_reasons.unknown_tool` |
| `mcp_stdio.py:120, 124` | `error_contract.rpc_errors.invalid_request` |
| `mcp_stdio.py:135` | `error_contract.rpc_errors.invalid_params` |
| `mcp_stdio.py:159` | `error_contract.rpc_errors.method_not_found` |
| `mcp_stdio.py:201, 208` | `error_contract.rpc_errors.parse_error` |
| `mcp_stdio.py:106` | `error_contract.storage_error_reasons.stdin_closed` |
| `daemon.py:63` | `error_contract.storage_error_reasons.unsafe_runtime_directory` |
| `daemon.py:151, 170` | `error_contract.storage_error_reasons.connection_interrupted` |
| `daemon.py:167` | `error_contract.storage_error_reasons.peer_uid` |
| `daemon.py:179` | `error_contract.storage_error_reasons.connection` |
| `daemon.py:253` | `error_contract.storage_error_reasons.daemon_exit` |
| `daemon.py:256` | `error_contract.storage_error_reasons.startup_timeout` |
| `daemon.py:419` | `error_contract.storage_error_reasons.daemon_stopping` |
| `store.py:260` | `error_contract.storage_error_reasons.delete_journaling` |
| `store.py:326` | `error_contract.storage_error_reasons.checkpoint_database` |
