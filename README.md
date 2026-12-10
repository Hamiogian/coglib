# coglib — Cognitive Library MCP

English | [简体中文](README.zh-CN.md)

`coglib` (`v2.3.0`) is a local, zero-dependency **Model Context Protocol (MCP)** server that gives AI agents a persistent **cognitive library** — a structured web of concepts, subjective beliefs, reasoning chains, and working boards that carries a continuing cognitive subject across sessions, context compactions, and models.

Built purely on the **Python 3.12+ standard library** (SQLite + local Unix Domain Socket daemon, zero third-party runtime dependencies).

> **Platform support:** Linux and Windows WSL (Python ≥ 3.12). Peer-credential authentication uses Linux `SO_PEERCRED`; macOS support (`LOCAL_PEERCRED`) is not yet implemented (PRs welcome).

---

## Why `coglib`?

Most agent memory tools treat memory as flat storage: dump transcripts or extracted facts, then retrieve chunks by vector similarity.

`coglib` solves a different problem: **epistemic continuity**. A fixed-weight LLM decides what to do from its context window, so across long multi-session work, the continuing cognitive subject lives in the library rather than in any single session or model. Whichever session binds the library becomes its present voice — starting from its beliefs, revising them when evidence shifts, and standing behind them.

### Key Capabilities

- **Three-Layer Natural Cognitive Extraction**
  1. **Concept layer (always visible):** Each concept has a short mnemonic address (`concept_ip`, uppercase `A–Z`), a free-form `name` (≤ 120 chars), and an overall `understanding` (≤ 500 chars) — visible even when the concept is folded.
  2. **Belief layer (working viewport):** `view_index` expands up to 15 concepts (your pinned `Focus` first, then most recently used), showing each entry's concise `belief` (≤ 1,000 chars) and subjective `confidence` (`high` / `medium` / `low`). Long indexes paginate into parallel-readable parts (`cursor` + `part`).
  3. **Deep reasoning layer (on demand):** Each entry's `explanation` (≤ 6,000 chars) and `evidence_chain` (≤ 4,000 chars) stay out of the main viewport until opened with `query_entry`, keeping active context bounded as the library grows.
- **Living `@IP` Dependency Web & Cognitive Backpropagation**
  - Any belief can cite another via `@CONCEPT-N` (e.g., `@METHOD-3`). Citations are strictly validated against live entries, and non-blocking hints surface bare `CONCEPT-N` mentions or stale addresses on write/read.
  - When a cited belief's `belief` text or `confidence` changes, every dependent entry enters **grey review** and is rendered **side by side** with the changed premise in write receipts and `list_reviews`.
  - When a cited belief is deleted, dependents enter **black broken-link review** and the dead IP stays locked from reuse until every broken reference is resolved.
  - **Anti-rubber-stamp gates:** Updating (`READ_BEFORE_UPDATE`), consolidating (`READ_BEFORE_CONSOLIDATE`), or reaffirming (`READ_BEFORE_ACK` + mandatory `reason` on `ack_review`) requires reading the full entry in the current session first.
- **Organic Concept Evolution**
  - `differentiate_concept` splits an emerging independent subject out of an existing concept and automatically creates an undirected live relation (`related:`).
  - `consolidate_entries` deepens 2+ beliefs within one concept into a sharper, higher-level belief while preserving their details in its explanation and evidence chain.
  - `merge_concept`, `move_entry`, `readdress_concept`, `relate_concepts`, and `unrelate_concepts` keep structure aligned with understanding — with automatic `@IP` rewriting across the entire library.
- **Working Boards for Continuous Handover (`Goal`, `Diary`, `Focus`)**
  - **`Goal`** states the current direction of work.
  - **`Focus`** pins up to 10 concepts to the front of `view_index`.
  - **`Diary`** holds unfolding short-term working state (separate from durable beliefs). When a diary page nears its configured byte limit, the agent absorbs lasting insights into beliefs, keeps only unfolding work on the page, and closes the page (`close_diary`).
- **Single-Writer Ownership & Human-Approved Takeover**
  - Each library has at most one active writer session at a time, and ownership persists after a session disconnects.
  - Hosts that supply native session metadata (`antigravity.google/conversation_id` or `ai.opencode/sessionID` in MCP `params._meta`) automatically resume their own library across daemon or system restarts while isolating concurrent sessions sharing one stdio process.
  - Any *different* session requesting an existing library receives `pending_approval` until a human approves or denies it via `coglib-admin requests` (atomically transferring ownership and revoking the prior session with `SESSION_REBOUND`).
- **Shared Core + Thin Harness Adapters**
  - All semantics, validation, rendering, and model-facing copy live in the shared MCP core (`coglib/contract.json` and `coglib/contract.zh.json`).
  - Thin adapters for **Antigravity (`agy`)**, **Codex CLI**, and **Claude Code** deliver the single-source system section into each host's highest available context channel.
- **Bilingual Model-Facing Locale (`en` / `zh`)**
  - Set `COGLIB_LOCALE=zh` for full Chinese tool descriptions, prompts, AUI views, errors, and guides (default: `en`). Library content itself may be written in any language regardless of locale.

---

## Architecture

```text
  AI Host (Antigravity / Codex / Claude Code / OpenCode / any stdio MCP client)
       │                                      │
       │ MCP stdio (JSON-RPC)                 │ optional thin harness adapter
       ▼                                      ▼ (hooks / rules / CLAUDE.md)
  coglib-mcp ──── auto-starts ───▶ coglib.daemon (local UDS, flock singleton, SO_PEERCRED)
                                       │               ▲
                                       │ SQLite        │ admin.sock (human CLI)
                                       ▼               │
                          <workspace>/.coglib/     coglib-admin
                          ├── registry.db
                          ├── libraries/<library_id>.db
                          ├── snapshots/
                          └── runtime.json
```

- **Data isolation:** All library databases live under `<workspace>/.coglib/`. Sockets and lockfiles live in Linux-native runtime storage (`$XDG_RUNTIME_DIR/coglib/` or `/tmp/coglib-<uid>/`), keeping WSL workspaces safe even on mounted paths.
- **Safe administration:** Read-only `coglib-admin` commands never mutate state or MRU order. Protected write commands (`admin-write`, `force-unbind`, `restore`, `delete-library`) automatically take a consistent SQLite snapshot before writing and require explicit confirmation.

---

## Quick Start

### 1. Install (Python ≥ 3.12, zero runtime dependencies)

```bash
git clone https://github.com/Hamiogian/coglib.git
cd coglib

# Option A: editable install (exposes global `coglib-mcp` and `coglib-admin`)
pip install -e . --no-build-isolation
# or with uv:
# uv tool install --editable .

# Option B: run directly without installing
./coglib/bin/coglib-admin --workspace /path/to/workspace status
```

### 2. Connect an MCP Client

#### Generic stdio MCP configuration

Add `coglib` to any standard stdio MCP client:

```json
{
  "mcpServers": {
    "coglib": {
      "command": "/path/to/coglib/coglib/bin/coglib-mcp",
      "args": ["--workspace", "/path/to/your/workspace"]
    }
  }
}
```

On the first MCP tool call, `coglib-mcp` automatically spawns the detached local daemon for that workspace.

#### Native Harness Adapters (Recommended for Antigravity, Codex, Claude Code)

Each adapter injects the shared system section (`coglib-admin brief <id> --system-section` or `standing-section`) without carrying its own prose. Run from the repository's permanent path (installers write absolute script paths), using the same `--workspace` as your MCP registration:

- **Antigravity (`agy`) — Global (recommended for one unified library across projects):**
  ```bash
  ./adapters/agy/coglib-hook install --global --workspace "$HOME"
  ```
  Installs `~/.gemini/config/plugins/coglib/` (`plugin.json`, `mcp_config.json`, `hooks.json`, `rules/AGENTS.md`). Also supports project-scoped installation with `--project /path/to/project`. Bound Antigravity sessions also receive a 400k-token context-budget maintenance + `/compact` reminder, a one-shot `Stop` guard if maintenance hasn't happened yet, and automatic system-section re-injection after compaction.

- **Codex CLI (project-scoped):**
  ```bash
  ./adapters/codex/coglib-hook install --project /path/to/project --workspace /path/to/workspace
  ```
  Registers `PostToolUse` (post-bind) and `SessionStart` (resume/compact) hooks in `.codex/hooks.json`, ensures `[mcp_servers.coglib]` in `.codex/config.toml` (`--part-bytes 36000`), and adds a conditional anchor to `AGENTS.md`. (The project must be trusted in Codex.)

- **Claude Code (project standing section + user-scope MCP):**
  ```bash
  claude mcp add --scope user --transport stdio coglib -- \
    /path/to/coglib/coglib/bin/coglib-mcp --workspace /path/to/workspace --part-bytes 45000

  ./adapters/claude-code/coglib-hook install --project /path/to/project --workspace /path/to/workspace
  ```
  Places coglib's library-free standing section into the project's `CLAUDE.md` while keeping the user-scope MCP registration intact.

### 3. Bind a Library & Approve Takeovers

Ask your agent to create or bind a cognitive library (e.g., *"Bind a coglib library for this project"*).

When a **new** session asks to continue an **existing** library, `bind_library` returns `pending_approval`. Approve or deny it from your terminal:

```bash
export COGLIB_WORKSPACE=/path/to/your/workspace
coglib-admin requests
```

---

## MCP Tools (`29` tools)

`coglib_guide` returns the mechanical reference manual when an agent needs exact syntax or field rules.

### Identity & Navigation

| Tool | Required Arguments | Optional Arguments | Purpose |
| --- | --- | --- | --- |
| `coglib_guide` | — | — | Read the mechanical operations guide |
| `list_libraries` | — | `query` | List active libraries in the workspace |
| `bind_library` | — (`library_id` to continue) | `name` (create), `library_id` / `reason` (continue), `request_id` | Create a new library or bind an existing one |
| `rename_library` | `name` | `request_id` | Rename the currently bound library (keeps ID) |
| `view_index` | — | `expanded_concepts`, `cursor`, `part` | View goal, diary, focus, expanded/folded concepts, and pending reviews (supports parallel `cursor` + `part` reads) |
| `query_concept` | `concept_ip` | — | Inspect one concept, its entries, and related concepts |
| `query_entry` | `entry_ip` | — | Read a complete entry (belief, explanation, evidence, references) |
| `search_entries` | `query` | `mode`, `concept_ip`, `entry_ip`, `cursor`, `limit` | Search across all 7 fields including folded concepts |
| `list_reviews` | — | — | Display pending grey/black reviews side by side with changed premises |

### Working Boards

| Tool | Required Arguments | Optional Arguments | Purpose |
| --- | --- | --- | --- |
| `read_diary` | — | `from_line` | Read the active diary page (paginated) |
| `write_diary` | `text` | `request_id` | Append to the active diary page |
| `edit_diary` | `old_text`, `new_text` | `request_id` | Edit an exact unique span on the active diary page |
| `close_diary` | — | `request_id` | Archive the current page (once trimmed below fallback) and open a fresh one |
| `set_goal` | `text` | `request_id` | Set or update the direction of work |
| `set_focus` | `concept_ips` | `request_id` | Pin up to 10 concepts to the front of `view_index` |

### Beliefs & Reviews

| Tool | Required Arguments | Optional Arguments | Purpose |
| --- | --- | --- | --- |
| `create_entry` | `entry_ip`, `belief`, `confidence`, `explanation`, `evidence_chain` | `request_id` | Add a new belief to a concept |
| `update_entry` | `entry_ip` (+ ≥ 1 content field) | `belief`, `confidence`, `explanation`, `evidence_chain`, `request_id` | Revise an existing belief (propagates grey reviews if `belief`/`confidence` changed) |
| `delete_entry` | `entry_ip` | `request_id` | Remove a belief (creates black broken-link reviews on dependents) |
| `consolidate_entries` | `source_entry_ips`, `entry_ip`, `belief`, `confidence`, `explanation`, `evidence_chain` | `request_id` | Deepen 2+ beliefs in one concept into a single sharper belief (rewrites inbound `@IP`s) |
| `ack_review` | `entry_ip`, `reason` | `target_ip`, `request_id` | Reaffirm a grey-reviewed belief after reading it with `query_entry` |

### Concept Structure

| Tool | Required Arguments | Optional Arguments | Purpose |
| --- | --- | --- | --- |
| `create_concept` | `concept_ip`, `name`, `understanding` | `request_id` | Create a new concept |
| `update_concept` | `concept_ip` (+ `name` or `understanding`) | `name`, `understanding`, `request_id` | Update a concept's name or overall understanding |
| `readdress_concept` | `concept_ip`, `new_concept_ip` | `request_id` | Change a concept's mnemonic IP (rewrites all `@IP` references) |
| `delete_concept` | `concept_ip` | `cascade`, `request_id` | Delete an empty concept (or cascade-delete with its entries) |
| `move_entry` | `entry_ip`, `target_concept_ip` | `target_entry_number`, `request_id` | Move a belief to another concept (rewrites `@IP` references) |
| `differentiate_concept` | `concept_ip`, `new_concept_ip`, `name`, `understanding`, `entry_ips` | `entry_number_map`, `request_id` | Split an independent concept out and auto-link the two |
| `merge_concept` | `concept_ip`, `target_concept_ip` | `entry_number_map`, `request_id` | Merge a concept into a target concept (transfers entries, refs, and relations) |
| `relate_concepts` | `concept_ip`, `other_concept_ip` | `request_id` | Add an undirected live relation between two concepts |
| `unrelate_concepts` | `concept_ip`, `other_concept_ip` | `request_id` | Remove an undirected relation between two concepts |

---

## Administration CLI (`coglib-admin`)

Global flags (`--workspace <dir>`, `--json`) come **before** the subcommand.

```bash
# Read-only inspection (zero side effects, preserves revision & MRU)
coglib-admin status
coglib-admin list [--query TEXT]
coglib-admin inspect <library_id>
coglib-admin entry <library_id> METHOD-1
coglib-admin search <library_id> "keyword" [--mode literal|all_terms] [--concept-ip METHOD] [--limit 5]
coglib-admin log <library_id> [--limit 50]
coglib-admin snapshot <library_id> [--out path.db]
coglib-admin brief <library_id> [--system-section]
coglib-admin standing-section
coglib-admin tool-schemas

# Approvals & daemon lifecycle
coglib-admin requests [--request-id ID --decision yes|no]
coglib-admin diary-thresholds [--trigger-bytes N --buffer-bytes N --fallback-bytes N]
coglib-admin stop-daemon

# Protected mutations (auto-snapshot before write + explicit confirmation)
coglib-admin rename <library_id> "New Subject Name"
coglib-admin admin-write <library_id> --action create|update|delete --entry-ip METHOD-1 ... [--yes]
coglib-admin force-unbind <library_id> [--yes]
coglib-admin restore <library_id> .coglib/snapshots/<file>.db [--yes]
coglib-admin delete-library <library_id> [--confirm-library-id <library_id>]
```

---

## Configuration & Environment Variables

| Variable / Flag | Default | Description |
| --- | --- | --- |
| `COGLIB_WORKSPACE` / `--workspace` | current working directory | Workspace directory containing `.coglib/` |
| `COGLIB_LOCALE` | `en` | Model-facing language (`en` or `zh`) |
| `COGLIB_RESULT_CHANNEL` / `--result-channel` | `text` | MCP result mode: `text` (AUI view only) or `both` (text + `structuredContent`) |
| `--part-bytes` (`coglib-mcp`) | `8192` (min `2048`) | Target byte size per `view_index` part (`read_diary` uses `8192`) |
| `COGLIB_DIARY_TRIGGER_BYTES` / `_BUFFER_BYTES` / `_FALLBACK_BYTES` | workspace defaults | Override daemon diary page size thresholds (bytes) |

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

All tests run purely on the Python 3.12+ standard library with zero external services or network access.

---

## Repository Layout

```text
.
├── adapters/             # Thin harness adapters for Antigravity (agy), Codex CLI, and Claude Code
├── coglib/               # Pure Python 3.12+ stdlib package (engine, SQLite store, UDS daemon, MCP stdio, CLI, contracts)
├── docs/
│   ├── contract.json     # Canonical English contract (single source of truth)
│   ├── contract.zh.json  # Chinese locale contract overlay
│   ├── locale-keys.md    # Localization key inventory & sync workflow
│   └── archive/          # Historical v1.2–v2.1 design drafts and evaluation notes
├── scripts/              # Locale maintenance utilities
├── tests/                # Automated unit, daemon, adapter, locale, and end-to-end MCP tests
├── LICENSE               # MIT License
├── pyproject.toml
├── README.md
└── README.zh-CN.md
```

---

## License

[MIT](LICENSE)
