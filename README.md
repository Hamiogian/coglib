# coglib — 认知图书馆 MCP（Cognitive Library）

`coglib`（v1.2.0）是为子代理设计的跨会话**认知信念库** MCP 服务，基于纯 Python 3.12 标准库实现（零第三方运行时依赖）。每个认知库承载一个跨会话连续的 Agent 认知主体（类似由主体亲手编撰、随思考持续演化的活体个人知识 Wiki），提供三层自然认知提取、自由流变的知识族组织、显式 `@IP` 认知更新反向传播与两级跨会话待复核（灰色警戒 / 黑色断链），并配套本地常驻守护进程与 WSL 后台管理 CLI。

完整设计规格与工具契约见 [docs/design.md](docs/design.md) 与 [docs/contract.json](docs/contract.json)。

## 核心特性

- **双通道 AUI 呈现与高注意力初始化分层**：MCP 返回将机器契约（`structuredContent` 严格 JSON）与上下文视图（`content[0].text` 高密度声明式中文视图）彻底解耦，认知读取以 `<coglib:self_beliefs>` 呈现，待复核仅在存在未解项时以 `<coglib:review_alert>` 醒目触发；同时将进入 Harness 系统提示词的 `initialize.instructions` 瘦身为高浓度注意力锚点（约 660 字符），完整操作细则沉淀于按需调用的 `coglib_guide`。
- **主体连续性与人工审批换绑**：同一认知库任一时刻仅绑定一个活跃会话；旧会话离线后归属仍持久保留，不同会话请求接续已有认知库立即返回 `pending_approval`，需由用户在 WSL 终端执行 `coglib-admin requests` 审批 `yes`/`no`，批准后原子切绑并即时吊销旧会话（`SESSION_REBOUND`）。
- **主体身份与重命名**：`library_id` 为唯一且持久不变的身份标识，`library_name` 为认知主体的可读名称并在 `view_index` 顶层呈现；AI 经 `rename_library` 仅可更名自己当前绑定的主体，人类管理员经 `coglib-admin rename <library_id> <new_name>` 可按 ID 立即改名。新建与改名均允许重名并在回执中给出同名库 ID 提示；快照恢复保留当前主体名称。
- **主体元认知与实时更新指引**：协议初始化说明与工具描述采用正面定义，引导 Agent 将库内信条视为自己可检验、可修订的信念起点，并在形成关键判断、规律反例或置信度变化时当即提纯入库，而将操作流水与临时待办留在库外。
- **WSL 友好的常驻后台与防误改**：
  - 通用标准 stdio MCP 前端（`coglib-mcp`）按需自动唤起脱离会话的本地 Unix Domain Socket 守护进程（`flock` 单例锁 + `(st_dev, st_ino)` 防大小写别名脑裂 + 双向 `SO_PEERCRED` UID 校验 + `daemon.sock` / `admin.sock` 通道隔离 + SQLite `synchronous=FULL` 落盘与 WAL/DELETE 自动适配）。
  - 数据保存在工作区隐藏目录 `.coglib/`（`registry.db`、`libraries/<library_id>.db`、`snapshots/`、`runtime.json`），socket 与锁文件放在 Linux 原生运行时目录（`$XDG_RUNTIME_DIR/coglib/` 或 `/tmp/coglib-<uid>/`）。
  - `coglib-admin` 日常查看命令默认纯只读零副作用；人工写/强解绑/回滚/删整库须显式子命令、二次确认（删整库手输完整 `library_id`）及改前自动 SQLite 在线备份。
- **三层自然认知提取与全库搜索**：族主题（始终可见）→ 信条与高/中/低置信度（按最近使用顺序统一排全库并自动展开前 15 族，每族上限 10 条，AI 自选正整数编号）→ 解说与证据链（按条目 IP 深读）。全库 6 字段字面/多词搜索覆盖折叠族，版本绑定不透明游标分页。
- **`@IP` 认知更新反向传播**：提交文本严格校验不存在的 `@IP` 与自引用 `@自己`；修改触发**灰色警戒**（可经 `update` 或 `ack_review` 解除），删除（含级联删族）触发**黑色断链**（锁定该黑色 IP 暂禁复用直至全库断链清完）；只要存在未解决待复核，每次修改操作回执持续提醒但不拦截。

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

### 3. WSL 后台日常维护（`coglib-admin`）

```bash
# 只读查看（零副作用，不改版本与 MRU）
coglib-admin status
coglib-admin list
coglib-admin inspect <library_id>
coglib-admin entry <library_id> METHOD-1
coglib-admin search <library_id> "关键词"
coglib-admin log <library_id>
coglib-admin snapshot <library_id>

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

## 运行验收测试

```bash
python3 -m unittest discover -s tests -v
```

## 目录结构

```text
.
├── coglib/             # 纯 Python 3.12 标准库包（含内置 contract.json 与 bin/ 入口）
├── docs/               # v1.2.0 设计规格书（design.md）与工具契约（contract.json）
├── tests/              # 自动化验收与回归测试
├── pyproject.toml      # 打包与全局脚本配置
└── README.md
```
