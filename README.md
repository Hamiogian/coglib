# coglib — 认知图书馆 MCP（Cognitive Library）

`coglib`（v2.2.0）是为 AI 设计的跨会话**认知图谱** MCP 服务，基于纯 Python 3.12 标准库实现（零第三方运行时依赖）。每个认知库承载一个跨会话连续的认知主体：主体寄存在库中，而不在任何模型或会话中。库由 AI 亲手撰写的**概念（concept）**与**信念条目**构成，提供三层自然认知提取、由分化或手动建立的概念关系、显式 `@IP` 认知更新反向传播与两级跨会话待复核（灰色警戒 / 黑色断链），并配套本地常驻守护进程与 WSL 后台管理 CLI。

产品系统语言（契约、工具描述、报错、AUI 视图、CLI）为英文；AI 填写的内容（概念名、理解、信条等）可用任意语言。

工具契约见 [docs/contract.json](docs/contract.json)。v1.2.0 基线设计见 [docs/design.md](docs/design.md)，v2.0.0 相对基线的变化见 [docs/design-v2.0-draft.md](docs/design-v2.0-draft.md)。

## 核心特性

- **概念与概念关系**：概念是认知中被识别为一体的那个东西，以 AI 自取的助记地址 `concept_ip`、自由命名的 `name`（≤ 120 码点）与整体理解 `understanding`（≤ 500 码点）表达。某一局部被认识清楚到足以独立时用 `differentiate` 分化，母子概念之间自动建立无向关系边；`merge` 时关系转接到目标，删除时关系消失并在回执列出；关系不传递，可用 `relate_concepts` 和 `unrelate_concepts` 建立或解除。
- **元认知化 AUI**：工具结果默认只返回英文渲染视图（`coglib-mcp --result-channel text`），保证任何 Harness 都把视图交给模型；程序化调用方可用 `--result-channel both` 额外取得 `structuredContent`。认知读取以 `<coglib:beliefs>` 呈现，待复核以 `<coglib:review_alert>` 触发；每个工具结果都为 AI 正在处理的概念附上 `related:` 行，引导注意力流向相关概念。新增、移入或合并条目后，回执可能提示重新审视这些信念是否仍属同一个概念。写入超出概念容量时返回 `CONCEPT_FULL`。
- **注意力特权由 Harness 适配承担**：`initialize_instructions` 只保留简短的契约说明；完整的主体关系、写入时机与概念图谱说明作为单一来源的 attention brief，由 `coglib-admin brief <library_id>` 输出，供各 Harness 适配（如 Codex hooks）在绑定、压缩与恢复后注入。
- **主体连续性与人工审批换绑**：同一认知库任一时刻仅绑定一个活跃会话；旧会话离线后归属仍持久保留，不同会话请求接续已有认知库立即返回 `pending_approval`，需由用户在 WSL 终端执行 `coglib-admin requests` 审批 `yes`/`no`，批准后原子切绑并即时吊销旧会话（`SESSION_REBOUND`）。
- **主体身份与重命名**：`library_id` 为唯一且持久不变的身份标识，`library_name` 为认知主体的可读名称并在 `view_index` 顶层呈现；AI 经 `rename_library` 仅可更名自己当前绑定的主体，人类管理员经 `coglib-admin rename <library_id> <new_name>` 可按 ID 立即改名。新建与改名均允许重名并在回执中给出同名库 ID 提示；快照恢复保留当前主体名称。
- **主体元认知与实时更新指引**：主体在库、认领为底线、身份为开放的邀请。说明与工具描述引导 AI 把主体的信念当作自己推理的起点并为之负责，在形成关键判断、规律反例或置信度变化时当即提纯入库，而将工作日志与临时待办写在日记中。
- **旧库自动迁移**：守护进程启动时，先备份 1.x、2.0.0 和 2.1.x 库，再迁移到 2.2.0 并创建空白日记首页。1.x 库同时迁移概念名、关系表和置信度；恢复旧快照时也会自动迁移。
- **WSL 友好的常驻后台与防误改**：
  - 通用标准 stdio MCP 前端（`coglib-mcp`）按需自动唤起脱离会话的本地 Unix Domain Socket 守护进程（`flock` 单例锁 + `(st_dev, st_ino)` 防大小写别名脑裂 + 双向 `SO_PEERCRED` UID 校验 + `daemon.sock` / `admin.sock` 通道隔离 + SQLite `synchronous=FULL` 落盘与 WAL/DELETE 自动适配）。
  - 数据保存在工作区隐藏目录 `.coglib/`（`registry.db`、`libraries/<library_id>.db`、`snapshots/`、`runtime.json`），socket 与锁文件放在 Linux 原生运行时目录（`$XDG_RUNTIME_DIR/coglib/` 或 `/tmp/coglib-<uid>/`）。
  - `coglib-admin` 日常查看命令默认纯只读零副作用；人工写/强解绑/回滚/删整库须显式子命令、二次确认（删整库手输完整 `library_id`）及改前自动 SQLite 在线备份。
- **三层自然认知提取与全库搜索**：概念的名称与整体理解（始终可见）→ 信条与 high/medium/low 置信度（默认先按焦点顺序展开，再按最近使用顺序补足，最多展开 15 个概念，AI 自选正整数编号）→ 解说与证据链（按条目 IP 深读）。全库 7 字段字面/多词搜索覆盖折叠概念，版本绑定不透明游标分页。
- **`@IP` 认知更新反向传播**：提交文本严格校验不存在的 `@IP` 与自引用 `@自己`；修改触发**灰色警戒**（可经 `update_entry` 或 `ack_review` 解除），删除（含级联删除概念）触发**黑色断链**（锁定该黑色 IP 暂禁复用直至全库断链清完）；只要存在未解决待复核，每次修改操作回执持续提醒但不拦截。

## MCP 工具

`coglib_guide` 是工具操作手册。遇到报错且报错信息不足以解决问题，或不确定某项操作的行为时，可查阅其中的参数、地址、限制与操作结果。

| 工具 | 必填参数 | 可选参数 |
| --- | --- | --- |
| `coglib_guide` | — | — |
| `list_libraries` | — | `query` |
| `bind_library` | `library_id`（仅续接时） | `name`（新建）或 `reason`（续接），`request_id` |
| `rename_library` | `name` | `request_id` |
| `view_index` | — | `expanded_concepts` 或 `cursor` |
| `query_concept` | `concept_ip` | — |
| `query_entry` | `entry_ip` | — |
| `search_entries` | `query` | `mode`、`concept_ip`、`entry_ip`、`cursor`、`limit` |
| `create_entry` | `entry_ip`、`belief`、`confidence`、`explanation`、`evidence_chain` | `request_id` |
| `update_entry` | `entry_ip`，以及 `belief`、`confidence`、`explanation`、`evidence_chain` 中至少一项 | `request_id` |
| `delete_entry` | `entry_ip` | `request_id` |
| `ack_review` | `entry_ip` | `target_ip`、`request_id` |
| `create_concept` | `concept_ip`、`name`、`understanding` | `request_id` |
| `update_concept` | `concept_ip`，以及 `name`、`understanding` 中至少一项 | `request_id` |
| `readdress_concept` | `concept_ip`、`new_concept_ip` | `request_id` |
| `delete_concept` | `concept_ip` | `cascade`、`request_id` |
| `move_entry` | `entry_ip`、`target_concept_ip` | `target_entry_number`、`request_id` |
| `differentiate_concept` | `concept_ip`、`new_concept_ip`、`name`、`understanding`、`entry_ips` | `entry_number_map`、`request_id` |
| `merge_concept` | `concept_ip`、`target_concept_ip` | `entry_number_map`、`request_id` |
| `relate_concepts` / `unrelate_concepts` | `concept_ip`、`other_concept_ip` | `request_id` |
| `read_diary` | — | `from_line` |
| `write_diary` | `text` | `request_id` |
| `edit_diary` | `old_text`、`new_text` | `request_id` |
| `close_diary` | — | `request_id` |
| `set_goal` | `text` | `request_id` |
| `set_focus` | `concept_ips` | `request_id` |

```jsonl
{"name":"create_concept","arguments":{"concept_ip":"METHOD","name":"方法论","understanding":"用反例检验推断的方法。"}}
{"name":"create_entry","arguments":{"entry_ip":"METHOD-1","belief":"反例能揭示隐藏假设。","confidence":"high","explanation":"对照不符合预期的样本。","evidence_chain":"见评审记录。"}}
{"name":"update_entry","arguments":{"entry_ip":"METHOD-1","confidence":"medium"}}
```

## 快速开始

### 1. 直接运行（免安装，Python ≥ 3.12）

```bash
# 查看后台状态
/path/to/coglib/coglib/bin/coglib-admin --workspace /path/to/workspace status

# 或以可编辑方式安装到本地环境，获得全局 coglib-mcp / coglib-admin 命令
pip install -e . --no-build-isolation
# （或使用 uv）
uv tool install --editable .
```

### 2. 配置 MCP 客户端（通用 stdio 入口）

在任意支持标准 stdio MCP 的客户端（Codex CLI、Antigravity、Claude Code 等）中配置：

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

首次由 MCP 客户端调用时，`coglib-mcp` 会自动在后台拉起常驻守护进程，无需手动启停。

Antigravity 发送 `params._meta["antigravity.google/conversation_id"]` 或 OpenCode 发送 `params._meta["ai.opencode/sessionID"]` 时，同一会话在进程或系统重启后自动续用已绑定的库，共享同一 stdio MCP 进程的并发会话各自独立。

`--part-bytes N` 指定 `view_index` 每部分的目标字节数（默认 8192，最小 2048）。`read_diary` 每页仍按 8192 字节划分。Codex 和 agy 的适配层分别以 36000 和 8192 注册；已有的自定义注册可在启动参数中设置对应数值。Claude Code 使用用户级 MCP 注册，项目安装器保留该注册，新建用户级注册的命令如下：

```bash
claude mcp add --scope user --transport stdio coglib -- \
  /path/to/coglib/coglib/bin/coglib-mcp --workspace /path/to/your/workspace --part-bytes 45000
```

### 3. WSL 后台日常维护（`coglib-admin`）

```bash
# 只读查看（零副作用，不改版本与 MRU）
coglib-admin status
coglib-admin list
coglib-admin inspect <library_id>
coglib-admin entry <library_id> METHOD-1
coglib-admin search <library_id> "关键词" [--concept-ip METHOD]
coglib-admin log <library_id>
coglib-admin snapshot <library_id>
coglib-admin brief <library_id>      # 输出供 Harness 适配注入的 attention brief
coglib-admin standing-section        # 输出不指名任何库的 coglib 常驻段

# 查看或设置工作区日记阈值（字节）
# 守护进程环境中的 COGLIB_DIARY_TRIGGER_BYTES、COGLIB_DIARY_BUFFER_BYTES、COGLIB_DIARY_FALLBACK_BYTES 分别覆盖对应配置
coglib-admin diary-thresholds
coglib-admin diary-thresholds --trigger-bytes 21504 --buffer-bytes 7168 --fallback-bytes 7168

# 审批异会话换绑请求（交互输入 yes / no）
coglib-admin requests

# 立即更新主体名称（保留 ID 与当前绑定）
coglib-admin rename <library_id> "新的主体名称"

# 显式受保护写操作（改前自动在线快照备份 + 二次确认）
coglib-admin force-unbind <library_id>
coglib-admin restore <library_id> .coglib/snapshots/<file>.db
coglib-admin delete-library <library_id>
coglib-admin stop-daemon
```

## Harness adapters

基础功能都在 MCP 服务里，跨宿主通用；需要进入宿主内部的部分（绑定后把系统段送进宿主能触达的最高层、压缩与恢复后重新送达）由各宿主的适配层负责。适配层不自带措辞：系统段（元认知 brief + 契约卡 + 续绑提示）写在 contract.json 的 adapter_texts 中，由 `coglib-admin brief <library_id> --system-section` 统一提供。

在项目中安装（可重复执行，保留已有配置）。`--workspace` 须与 coglib MCP 服务使用的工作区相同；请在部署后的仓库位置执行，因为安装写入的是适配脚本的绝对路径。

```bash
./adapters/claude-code/coglib-hook install --project /path/to/project --workspace /path/to/workspace
./adapters/codex/coglib-hook install --project /path/to/project --workspace /path/to/workspace
./adapters/agy/coglib-hook install --project /path/to/project --workspace /path/to/workspace
```

- Claude Code：从 v2.2 起，install 将 coglib 常驻段写入项目的 `CLAUDE.md`，不再部署 mod，并移除旧的 `.claude/skills/coglib/` 和 v2.0 的 coglib settings hooks。MCP 服务仍使用用户级注册。
- Codex：在 `.codex/hooks.json` 注册 PostToolUse（绑定后）与 SessionStart（resume/compact）hooks，以 developer 上下文注入系统段；补齐缺失的 coglib MCP 注册；在 `AGENTS.md` 写入条件式锚点。项目须为 Codex 的受信任项目，hooks 须经用户信任。
- Antigravity：生成工作区插件 `.agent/plugins/coglib/`（plugin.json、mcp_config.json、hooks.json、rules/AGENTS.md），并移除 v2.0 写入 `.agent/hooks.json` 的分组与 `GEMINI.md` 中的规则块。

已绑定 coglib 的 Antigravity 会话达到 40 万 tokens 时，插件会提示整理认知库并提醒用户运行 `/compact`，在尚未整理时通过 Stop hook 继续一次，并在检测到压缩后重新注入系统段与恢复提示。

Antigravity 也支持全局安装，插件写入 `~/.gemini/config/plugins/coglib/`。

```bash
./adapters/agy/coglib-hook install --global --workspace /path/to/workspace
```

## 运行验收测试

```bash
python3 -m unittest discover -s tests -v
```

## 目录结构

```text
.
├── adapters/           # Claude Code（mod）、Codex（项目 hooks）与 Antigravity（工作区插件）的适配层
├── coglib/             # 纯 Python 3.12 标准库包（含内置 contract.json 与 bin/ 入口）
├── docs/               # 工具契约（contract.json）、v1.2.0 基线设计（design.md）与 v2.0.0 设计（design-v2.0-draft.md）
├── tests/              # 自动化验收与回归测试
├── pyproject.toml      # 打包与全局脚本配置
└── README.md
```
