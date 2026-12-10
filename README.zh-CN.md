# coglib — 认知图书馆 MCP（Cognitive Library）

[English](README.md) | 简体中文

`coglib`（`v2.3.0`）是一个本地、零外部依赖的 **Model Context Protocol（MCP）** 服务，为 AI 智能体提供持久化的**认知库（cognitive library）**——由概念、主观信念、推理与证据链以及工作板构成的活认知网络，使认知主体能够跨越会话、上下文压缩与模型切换而持续生长。

完全基于 **Python 3.12+ 标准库** 实现（SQLite + 本地 Unix Domain Socket 常驻守护进程，零第三方运行时依赖）。

> **平台支持：** Linux 与 Windows WSL（Python ≥ 3.12）。本地对等进程鉴权使用 Linux `SO_PEERCRED`；macOS（`LOCAL_PEERCRED`）暂未适配，欢迎提交 PR。

---

## 为什么做 `coglib`？

大多数 Agent 记忆工具做的是平面存储：把对话记录或零散事实存下来，再按向量相似度检索片段。

`coglib` 解决的是另一个问题：**认识论上的连续性（epistemic continuity）**。权重固定的大语言模型靠上下文决定每一步行为，因此在跨会话长程工作中，连续的认知主体寄存在认知库里，而不是任何单次会话或单个模型里。绑定认知库的会话成为主体此刻的执笔者——以已有信念为推理起点，随新证据修订判断，并为之负责。

### 核心特性

- **三层自然认知提取**
  1. **概念层（始终在场）：** 每个概念有 AI 自取的助记地址 `concept_ip`（大写字母 `A–Z`）、自由命名的 `name`（≤ 120 字符）与整体理解 `understanding`（≤ 500 字符），折叠状态下依然完整可见。
  2. **信念层（有界工作视口）：** `view_index` 默认展开最多 15 个概念（优先按 `Focus` 焦点顺序，再按最近使用补足），呈现精炼信条 `belief`（≤ 1,000 字符）与主观置信度 `confidence`（`high` / `medium` / `low`）。较长索引自动分段并支持并行读取（`cursor` + `part`）。
  3. **深层推理与溯源（按需加载）：** `explanation`（≤ 6,000 字符）与 `evidence_chain`（≤ 4,000 字符）在需要深究时经 `query_entry` 按需读出，让工作上下文随库增长仍保持有界。
- **活的 `@IP` 依赖网与认知更新反向传播**
  - 任意信念正文可用 `@CONCEPT-N`（如 `@METHOD-3`）引用另一条信念。系统严格校验目标存在且禁止自引用，并在读写回执中以非阻塞提示提醒遗漏 `@` 前缀的裸地址。
  - 当被引用条目的 `belief` 或 `confidence` 发生变化时，所有依赖条目进入**灰色待复核**，并在写回执与 `list_reviews` 中将变化后的前提与受影响的下游信念**并排对照呈现**。
  - 当被引用条目被删除时，依赖条目进入**黑色断链**并锁定该死亡 IP 暂禁复用，直至全库断链清理完毕。
  - **防走过场门禁：** 修改（`READ_BEFORE_UPDATE`）、合并（`READ_BEFORE_CONSOLIDATE`）或确认保留（`READ_BEFORE_ACK` + `ack_review` 必填 `reason`）前，均要求在当前会话先用 `query_entry` 完整读过该条目。
- **概念的自然生长与深化**
  - `differentiate_concept` 在某个局部认识清晰到足以独立时将其分化为新概念，并自动在母子概念间建立无向关系边（`related:`）。
  - `consolidate_entries` 将同一概念下的 2 条及以上具体信念深化提炼为一条更深刻、更具普遍性的信念，同时把原细节保留在解说与证据链中，并自动改写全库入站 `@IP` 引用。
  - `merge_concept`、`move_entry`、`readdress_concept`、`relate_concepts`、`unrelate_concepts` 随认识演进重构图谱结构并自动同步引用。
- **跨会话接续工作板（`Goal`、`Diary`、`Focus`）**
  - **`Goal`** 记录当前工作方向。
  - **`Focus`** 指定最多 10 个常驻展开在 `view_index` 前排的核心概念。
  - **`Diary`** 承载进行中的短期工作记忆（与长期信念分离）；日记页接近阈值时，引导主体先将值得沉淀的认识提纯为信念、只保留未完事项后再合页（`close_diary`）。
- **单执笔者归属与人工审批换绑**
  - 每个认知库任一时刻仅绑定一个活跃执笔会话，旧会话离线后归属仍持久保留。
  - 当宿主在 MCP `params._meta` 中提供原生会话标识（如 Antigravity 的 `antigravity.google/conversation_id` 或 OpenCode 的 `ai.opencode/sessionID`）时，同一对话在守护进程或系统重启后可免重复审批自动续绑，且共享同一 stdio 进程的并发会话彼此严格隔离。
  - **不同会话**请求接管已有认知库时返回 `pending_approval`，需人类在终端通过 `coglib-admin requests` 审批（批准后原子切绑并即时吊销旧会话 `SESSION_REBOUND`）。
- **共享核心 + 薄宿主适配层**
  - 所有产品语义、校验逻辑、AUI 渲染与模型可见文案统一由共享层维护（`coglib/contract.json` 与 `coglib/contract.zh.json`）。
  - **Antigravity（`agy`）**、**Codex CLI** 与 **Claude Code** 的薄适配插件只负责把单一来源的系统段送达宿主可触及的最高上下文通道，不自带产品措辞。
- **中英双语模型界面（`COGLIB_LOCALE=en|zh`）**
  - 内置完整英文（默认）与中文（`COGLIB_LOCALE=zh`）两套工具描述、引导段、AUI 视图、报错与手册；库内填写的认知内容本身不受系统语言限制，可用任意语言书写。

---

## 系统架构

```text
  AI 宿主（Antigravity / Codex / Claude Code / OpenCode / 任意 stdio MCP 客户端）
       │                                      │
       │ MCP stdio（JSON-RPC）                │ 可选薄宿主适配层
       ▼                                      ▼（hooks / rules / CLAUDE.md）
  coglib-mcp ──── 按需自启 ───▶ coglib.daemon（本地 UDS、flock 单例、SO_PEERCRED 鉴权）
                                     │                 ▲
                                     │ SQLite          │ admin.sock（人类管理 CLI）
                                     ▼                 │
                        <workspace>/.coglib/       coglib-admin
                        ├── registry.db
                        ├── libraries/<library_id>.db
                        ├── snapshots/
                        └── runtime.json
```

- **数据隔离与安全落盘：** 所有库文件集中在 `<workspace>/.coglib/`，socket 与锁文件放在 Linux 原生运行时目录（`$XDG_RUNTIME_DIR/coglib/` 或 `/tmp/coglib-<uid>/`），在 WSL 下同样稳健。
- **防误操作管理：** `coglib-admin` 日常查看命令默认纯只读零副作用（不改版本与 MRU）；受保护写操作（`admin-write`、`force-unbind`、`restore`、`delete-library`）改前自动生成一致 SQLite 快照并要求显式确认。

---

## 快速开始

### 1. 安装（Python ≥ 3.12，零运行时依赖）

```bash
git clone https://github.com/Hamiogian/coglib.git
cd coglib

# 方式 A：可编辑安装（全局提供 `coglib-mcp` 和 `coglib-admin` 命令）
pip install -e . --no-build-isolation
# 或使用 uv：
# uv tool install --editable .

# 方式 B：免安装直接运行
./coglib/bin/coglib-admin --workspace /path/to/workspace status
```

### 2. 接入 MCP 客户端

#### 通用 stdio MCP 配置

在任意支持标准 stdio MCP 的客户端中配置：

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

首次发起 MCP 工具调用时，`coglib-mcp` 会自动拉起该工作区的本地常驻守护进程，无需手动启停。

#### 宿主原生适配层（推荐用于 Antigravity、Codex、Claude Code）

各适配层负责在绑定、压缩与恢复时把共享层的系统段注入宿主的最高上下文通道。请在仓库的固定路径下执行安装（会写入适配脚本绝对路径），并保持 `--workspace` 与 MCP 配置一致：

- **Antigravity（`agy`）—— 全局安装（推荐，跨项目统一管理认知库）：**
  ```bash
  ./adapters/agy/coglib-hook install --global --workspace "$HOME"
  ```
  写入 `~/.gemini/config/plugins/coglib/`（含 `plugin.json`、`mcp_config.json`、`hooks.json`、`rules/AGENTS.md`）；也支持 `--project /path/to/project` 项目级安装。已绑定 coglib 的 Antigravity 会话在达到 40 万 tokens 时会自动提醒整理认知库并提示 `/compact`，尚未整理时由 `Stop` hook 提醒继续一次，并在检测到压缩后自动重注系统段与恢复提示。

- **Codex CLI（项目级）：**
  ```bash
  ./adapters/codex/coglib-hook install --project /path/to/project --workspace /path/to/workspace
  ```
  在 `.codex/hooks.json` 注册 `PostToolUse`（绑定后）与 `SessionStart`（恢复/压缩后）hooks，补齐 `.codex/config.toml` 的 `[mcp_servers.coglib]`（`--part-bytes 36000`），并在 `AGENTS.md` 写入条件式锚点（项目须在 Codex 中设为受信任）。

- **Claude Code（项目常驻段 + 用户级 MCP）：**
  ```bash
  claude mcp add --scope user --transport stdio coglib -- \
    /path/to/coglib/coglib/bin/coglib-mcp --workspace /path/to/workspace --part-bytes 45000

  ./adapters/claude-code/coglib-hook install --project /path/to/project --workspace /path/to/workspace
  ```
  将不指名具体库的 `coglib` 常驻段写入项目 `CLAUDE.md`，并保留用户级 MCP 注册。

### 3. 绑定认知库与审批换绑

在对话中让 Agent 创建或绑定认知库即可。当**另一个新会话**申请接续已有认知库时，`bind_library` 会返回 `pending_approval`，在终端执行以下命令审批：

```bash
export COGLIB_WORKSPACE=/path/to/your/workspace
coglib-admin requests
```

---

## MCP 工具清单（共 29 个）

`coglib_guide` 提供机械操作规则手册，供模型在遇到报错或确认参数格式时按需查阅。

### 身份与读取

| 工具 | 必填参数 | 可选参数 | 用途 |
| --- | --- | --- | --- |
| `coglib_guide` | — | — | 查阅机械规则手册 |
| `list_libraries` | — | `query` | 列出当前工作区中的活跃认知库 |
| `bind_library` | —（续接时填 `library_id`） | `name`（新建）、`library_id` / `reason`（续接）、`request_id` | 新建或绑定已有认知库 |
| `rename_library` | `name` | `request_id` | 更改当前绑定主体的名称（ID 不变） |
| `view_index` | — | `expanded_concepts`、`cursor`、`part` | 查看目标、日记、焦点、展开/折叠概念与待复核（支持 `cursor` + `part` 并行读分段） |
| `query_concept` | `concept_ip` | — | 查看单个概念的完整理解、条目与相关概念 |
| `query_entry` | `entry_ip` | — | 深读单条信念的完整解说、证据链与引用关系 |
| `search_entries` | `query` | `mode`、`concept_ip`、`entry_ip`、`cursor`、`limit` | 全库 7 字段搜索（覆盖折叠概念） |
| `list_reviews` | — | — | 并排查看所有未解决的灰色警戒与黑色断链 |

### 工作板

| 工具 | 必填参数 | 可选参数 | 用途 |
| --- | --- | --- | --- |
| `read_diary` | — | `from_line` | 分页阅读当前日记页 |
| `write_diary` | `text` | `request_id` | 向当前日记页追加记录 |
| `edit_diary` | `old_text`、`new_text` | `request_id` | 精确替换当前日记页中的唯一片段 |
| `close_diary` | — | `request_id` | 精简吸收后归档当前页并开启新页 |
| `set_goal` | `text` | `request_id` | 设置或更新当前工作方向 |
| `set_focus` | `concept_ips` | `request_id` | 设定最多 10 个置顶展开的焦点概念 |

### 信念与复核

| 工具 | 必填参数 | 可选参数 | 用途 |
| --- | --- | --- | --- |
| `create_entry` | `entry_ip`、`belief`、`confidence`、`explanation`、`evidence_chain` | `request_id` | 在概念下新建一条信念 |
| `update_entry` | `entry_ip`（及至少一个内容字段） | `belief`、`confidence`、`explanation`、`evidence_chain`、`request_id` | 修订信念（`belief`/`confidence` 变化时触发下游灰审） |
| `delete_entry` | `entry_ip` | `request_id` | 删除信念（下游产生黑色断链并锁定 IP） |
| `consolidate_entries` | `source_entry_ips`、`entry_ip`、`belief`、`confidence`、`explanation`、`evidence_chain` | `request_id` | 将同概念下 2+ 条信念深化合并为更精炼的一条（自动改写入站 `@IP`） |
| `ack_review` | `entry_ip`、`reason` | `target_ip`、`request_id` | 经 `query_entry` 补读后写明理由确认保留灰审条目 |

### 概念结构

| 工具 | 必填参数 | 可选参数 | 用途 |
| --- | --- | --- | --- |
| `create_concept` | `concept_ip`、`name`、`understanding` | `request_id` | 新建概念 |
| `update_concept` | `concept_ip`（及 `name` 或 `understanding`） | `name`、`understanding`、`request_id` | 更新概念名称或整体理解 |
| `readdress_concept` | `concept_ip`、`new_concept_ip` | `request_id` | 修改概念地址（全库自动改写 `@IP`） |
| `delete_concept` | `concept_ip` | `cascade`、`request_id` | 删除空概念（或级联删除其下条目） |
| `move_entry` | `entry_ip`、`target_concept_ip` | `target_entry_number`、`request_id` | 跨概念迁移条目（自动改写 `@IP`） |
| `differentiate_concept` | `concept_ip`、`new_concept_ip`、`name`、`understanding`、`entry_ips` | `entry_number_map`、`request_id` | 从原概念分化出独立新概念并自动连边 |
| `merge_concept` | `concept_ip`、`target_concept_ip` | `entry_number_map`、`request_id` | 将概念合并入目标概念（迁移条目、引用与关系边） |
| `relate_concepts` | `concept_ip`、`other_concept_ip` | `request_id` | 建立两个概念间的无向关系边 |
| `unrelate_concepts` | `concept_ip`、`other_concept_ip` | `request_id` | 解除两个概念间的关系边 |

---

## 管理命令行（`coglib-admin`）

全局选项（`--workspace <dir>`、`--json`）需放在子命令**之前**。

```bash
# 只读查看（零副作用，不改版本与 MRU）
coglib-admin status
coglib-admin list [--query 关键词]
coglib-admin inspect <library_id>
coglib-admin entry <library_id> METHOD-1
coglib-admin search <library_id> "关键词" [--mode literal|all_terms] [--concept-ip METHOD] [--limit 5]
coglib-admin log <library_id> [--limit 50]
coglib-admin snapshot <library_id> [--out path.db]
coglib-admin brief <library_id> [--system-section]
coglib-admin standing-section
coglib-admin tool-schemas

# 审批与守护进程管理
coglib-admin requests [--request-id ID --decision yes|no]
coglib-admin diary-thresholds [--trigger-bytes N --buffer-bytes N --fallback-bytes N]
coglib-admin stop-daemon

# 受保护写操作（改前自动快照备份 + 显式确认）
coglib-admin rename <library_id> "新的主体名称"
coglib-admin admin-write <library_id> --action create|update|delete --entry-ip METHOD-1 ... [--yes]
coglib-admin force-unbind <library_id> [--yes]
coglib-admin restore <library_id> .coglib/snapshots/<file>.db [--yes]
coglib-admin delete-library <library_id> [--confirm-library-id <library_id>]
```

---

## 配置与环境变量

| 环境变量 / 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `COGLIB_WORKSPACE` / `--workspace` | 当前工作目录 | 存放 `.coglib/` 数据的根目录 |
| `COGLIB_LOCALE` | `en` | 模型可见界面语言（`en` 或 `zh`） |
| `COGLIB_RESULT_CHANNEL` / `--result-channel` | `text` | MCP 返回通道：`text`（仅 AUI 视图）或 `both`（视图 + `structuredContent`） |
| `--part-bytes`（`coglib-mcp`） | `8192`（最小 `2048`） | `view_index` 单分段目标字节数（`read_diary` 固定 `8192`） |
| `COGLIB_DIARY_TRIGGER_BYTES` / `_BUFFER_BYTES` / `_FALLBACK_BYTES` | 工作区默认配置 | 覆盖守护进程的日记页字节阈值 |

---

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

全部测试仅依赖 Python 3.12+ 标准库，无需外部服务或网络访问。

---

## 目录结构

```text
.
├── adapters/             # Antigravity（agy）、Codex CLI 与 Claude Code 薄适配层
├── coglib/               # 纯 Python 3.12+ 标准库包（引擎、SQLite 存储、UDS 守护进程、MCP stdio、CLI、契约）
├── docs/
│   ├── contract.json     # 英文权威契约（单一文字来源）
│   ├── contract.zh.json  # 中文界面覆盖契约
│   ├── locale-keys.md    # 本地化键清单与同步说明
│   └── archive/          # v1.2–v2.1 早期设计稿与评测记录归档
├── scripts/              # 本地化辅助脚本
├── tests/                # 单元、守护进程、适配层、多语言与端到端 MCP 验收测试
├── LICENSE               # MIT 协议
├── pyproject.toml
├── README.md
└── README.zh-CN.md
```

---

## 开源协议

[MIT](LICENSE)
