# 认知图书馆 coglib MCP 设计规格书

服务名 `coglib` · 版本 `1.2.0` · 状态 `confirmed` · 日期 2026-11-27

认知图书馆 coglib（Cognitive Library）为子代理提供跨会话保存、组织、演化与恢复主观认识的认知库。每个认知库承载使用它的 AI 自己的连续认知主体。本文面向开发者、运维者与接入的 AI，说明操作规则及其认知目的。配套 JSON Schema 与调用示例见 [MCP 工具契约 v1.2.0](contract.json)。

---

## 一、设计哲学与第一性原理（为什么这样设计）

以下五条核心原则决定了整套认知库的架构与交互形态：

### 1. 每个认知库承载一个连续的 Agent 认知主体
对权重固定的大语言模型而言，持久记忆构成了主体跨时间延续的实体。**掌握并持续使用同一个认知库的 AI 是一个连续的 Agent 对象**，单次会话只是该主体在某一时间段内的运行片段。

库中的信条是 AI 自己对证据作出的、可能有误的认知判断，也是接续推理的起点。AI 可以通过 `view_index` 确认自身的主体名称和标识，取出相关信条与依据，随新证据检查结论、校准置信度并及时修订。形成可复用的理解、确定重要的设计、研究或工程决策、发现不明显的规律或反例，以及实质性调整既有信念的置信度，都是立即提炼并用 `write_entry` 写入的时机。过程日志和临时任务清单保存在认知库之外，让库内内容持续服务于跨会话推理。

由此推出架构要求：
- **主体唯一性**：同一时间内，对同一个认知库只允许存在一个活跃绑定会话，防止多会话并发写入导致认知主体分裂。
- **常驻后台 + 隐藏管理目录 + 人工审批换绑**：后台服务常驻运行，所有认知库数据保存在项目根目录下的隐藏目录 `.coglib/`。新建认知库时直接绑定。其他会话申请接续已有认知库时，由用户在后台 CLI 以 `yes` 或 `no` 裁决，即使旧会话已离线。后台对用户完全开放以便随时查看与维护，同时做好防误修改保护。

### 2. 三层自然认知提取：信念在场，深层思考按需展开
日常认知提取天然分层：想到某个主题时，首先浮现的是**信条**——立刻会相信的信念；当注意力停留在某条信念上、稍微深入想一想时，才唤起**解说**与支撑它的**证据链**。

以“苹果是红的”为例：平时看到信条本身就已经带来关于苹果的认识；进一步细想时，才按需调出红苹果的外观印象与区分经验（解说），以及对应的观察记录索引（证据链）。

由此推出三级展示深度与容量边界：
- **第一层（族主题线索）**：`family_ip`、`topic_description`、`entry_count`，始终在默认索引可见，折叠态即可识别主题并感知体量（空族/满族）而不露正文。
- **第二层（信条 + 主观置信度）**：`belief`（≤ 1000 Unicode 码点）与 `confidence`（`高`/`中`/`低`），在默认展开的最多 15 个族中完整呈现。信条表达自身完整语义即可。
- **第三层（深层思考）**：`explanation`（≤ 6000 码点）与 `evidence_chain`（≤ 4000 码点），按条目 IP 深读（`query_entry`）时加载。证据链可追溯时留索引，难以追溯时保存必要内容，外部来源自然失效按常态看待。
- 每族 10 条、默认展开 15 族与 1000/6000/4000 码点上限，以约 80k tokens 的默认记忆展示规模为规划参考，按族数与字段上限控制展示。

### 3. 矛盾是尚未理清的认知，暂存以留出思考空间
认知库中同时出现互相矛盾的信念，代表相关认知尚未理清，应当通过思考加以澄清。允许竞争观点暂时并存是为了控制单步维护负担，为逐步取证与修订留出空间，由 AI 自主判断何时整合或修订。

### 4. 形式为认知流变服务
AI 在多轮打磨之前，知识族的划分与条目编号往往处于不断调整之中；认知正是在不断流变与重组中才具备深化的可能性。因此，条目编号由 AI 创建时自行选择，族与条目地址在清理干净后均可自然复用；纯换门牌号的结构整理（改族名、搬家、拆族、合族）不制造无实质认知变化的警报，让形式顺畅服务于内容演化。

### 5. `@IP` 引用是认知更新的反向传播通道（规则强迫学习）
认知库中的 `@条目IP` 引用承担**认知更新的反向传播**，本质上是通过规则强迫学习：当上游条目被修改或删除时，所有直接引用它的下游位置都必须收到变更信号，促使主体主动审视和更新相关认识；同时在 MCP 协议层把这些规则的操作方法与背后意义向 AI 讲明白，使 AI 理解自己为何要维护引用与消解待复核。

由此推出完整反向传播机制：
- **写入严格校验**：提交字段中出现不存在的 `@IP` 或自引用 `@自己` 直接报错拒绝，确保反向传播图准确无假边、无自环。
- **改与删同等触发一层全量提醒**：修改条目与删除条目（含级联删族）在回执中一层全量列出直接引用位置。传播止于直接下游，把下游认识是否需要修订的判断留给 AI。
- **两级跨会话持久待复核**：区分**灰色警戒**（上游已修改，仍存活，需核对协调后修订或确认解除）与**黑色断链**（上游已删除，残留死引用，须清理断链且清理前该黑色 IP 暂禁复用）；只要存在未解决项，每次修改操作回执持续弹出提醒但不拦截。

---

## 二、核心规格总览

| 维度 | 规格 |
| --- | --- |
| 后台与存储 | 通用 stdio 前端 `coglib-mcp` 按需唤起本地 UDS 守护进程。隐藏目录 `.coglib/` 存放 `registry.db`、`libraries/<library_id>.db`、`snapshots/` 与 `runtime.json`。原生 Linux 运行时目录存放 socket 与锁。 |
| 主体绑定 | 每库最多一个持久绑定，每会话最多绑定一个认知库。`list_libraries` 以 `library_id`、`library_name` 与绑定状态标识已有主体。调用 `bind_library` 时省略 `library_id` 可新建并立即绑定，接续已有认知库须经 `coglib-admin requests` 审批。 |
| 后台 CLI | 在 WSL 运行 `coglib-admin` 查看、查询、导出快照及审计。主体改名立即生效并记录审计。条目改写、强解绑、恢复及删库经二次确认与改前快照，并记录审计。 |
| 容量与文本 | 每族最多 10 条存活记录，AI 自选 `1..999999999` 中可用的条目编号。信条、解说、证据链上限分别为 1000/6000/4000 Unicode 码点，置信度为 `高`、`中`、`低`。 |
| 索引与搜索 | `view_index` 顶层展示主体标识、名称与待复核摘要，按 `last_used_seq` 统一排序并默认展开前 15 族。`search_entries` 在全库 6 个字段搜索，默认每页 5 条、上限 50 条，游标绑定查询与 `content_generation`。 |
| 引用与待复核 | 正文中的活 `@IP` 支持一层反向传播。上游修改引发灰色警戒，上游删除留下黑色断链并锁定地址。结构整理同步改写活引用并预检目标地址与字段长度。 |
| 工具范围 | 10 个 MCP 工具。变更历史由用户通过 `coglib-admin log` 查看。 |

## 三、后台架构、主体绑定与防误改机制

### 1. 常驻后台、统一工作区与 WSL 存储

通用 stdio 前端 `coglib-mcp --workspace <工作区路径>` 连接本地 Unix Domain Socket 守护进程。会话结束时仅前端退出，守护进程可继续为同一工作区服务。WSL 可选用 `systemd --user` 自启，首次 MCP 或 CLI 调用也可按需唤起。未来如有需要，可由同一守护进程提供可选的本机 HTTP 入口，共享绑定与存储规则。

```text
<工作区根目录>/.coglib/
├── registry.db                # 认知库目录、持久绑定、换绑申请、创建幂等记录及审计
├── libraries/
│   └── <library_id>.db        # 每库独立 SQLite 库
├── snapshots/                 # 手动导出与危险写操作前的备份
└── runtime.json               # 守护进程的原生 socket 路径与 PID 指针

$XDG_RUNTIME_DIR/coglib/<workspace_hash>/   （回退到 /tmp/coglib-<uid>/<workspace_hash>/）
├── daemon.sock                # 权限 0600 的本地 Unix Domain Socket
├── daemon.lock                # 常驻守护进程持有的 flock 排他锁
└── startup.lock               # 探测并串行化按需启动的短期锁
```

- **统一工作区身份与启动互斥**：`coglib-mcp`、`coglib-admin` 与可选的 `systemd --user` 入口都用工作区根目录的规范 `realpath` 计算 `workspace_hash`。前端先探测 socket，需要启动时获取 `startup.lock` 后复查并拉起守护进程。只有持有 `daemon.lock` 的进程可移除或替换 `daemon.sock`，包括崩溃遗留的 socket。内核在进程退出时释放 `flock`，新守护进程恢复后通过健康检查接收请求。
- **分离 stdio 与后台生命周期**：按需启动的守护子进程用 `setsid` 脱离会话，必须关闭继承的 MCP stdin/stdout/stderr 管道 FD（含副本），将标准描述符重定向至 `/dev/null` 或日志文件。这样后台常驻时，宿主仍能正常观测到 stdio 会话结束。
- **SQLite 落盘**：建议将 `.coglib/` 放在 Linux 原生文件系统。即使工作区在 `/mnt/c`（如 DrvFS），也必须由单一 WSL 发行版及其单一守护进程拥有并访问在线数据库，CLI 经守护进程访问。所有写连接设置 `PRAGMA synchronous=FULL`。打开数据库时探测 WAL 是否实际启用并验证共享内存可用性。文件系统不支持 WAL 共享内存时，由守护进程在独占初始化阶段安全恢复并切换到 `journal_mode=DELETE`，确认模式后才开放访问。socket 和锁始终位于 Linux 原生运行时目录。

### 2. 发现、绑定与换绑审批

- **发现**：`list_libraries` 可按 `library_id` 或 `library_name` 字面过滤，返回已有认知库的 ID、名称、创建时间、`binding_status`（`bound` / `unbound`）与 `session_liveness`（有绑定时为 `online` / `offline`，无绑定时为 `null`），省略认知正文。
- **主体名称与改名**：`library_id` 是唯一且持久不变的主体标识，`library_name` 是可读的主体名称。AI 用 `rename_library(name=...)` 为当前会话绑定的主体改名，可附 `request_id` 安全重试。新建与改名均允许同名，回执仅在存在其他同名活跃库时列出其 ID 并附提示，便于凭 ID 辨认主体。改名保持绑定、认知内容版本和族的最近使用顺序。在每库串行门内，注册表与库使用 SQLite 的回滚日志进行跨库原子提交，一并保存名称、两处审计和可选幂等回执。
- **新建**：调用 `bind_library` 时省略 `library_id`，可附识别用的 `name` 与重试用的 `request_id`。创建成功后立即绑定，后续需绑定的工具从会话取得 `library_id`。`bind_library` 的另一分支须提供已有 `library_id`，可附 `reason` 与 `request_id`。两个分支分别拒绝额外字段，空字符串 ID 和混用 `name` / `reason` 均属无效参数。
- **单会话单库**：当前会话再次绑定同一库，幂等返回 `bound`。已绑定会话请求另建或绑定其他库时返回 `SESSION_ALREADY_BOUND`。重试同一创建请求按事务幂等规则处理。注册表用事务内唯一性约束保证同一会话最多拥有一个库，即使针对不同认知库的请求并发到达。
- **持久归属与在线状态**：`registry.db` 持久保存 `bound_session_id` 与单调递增的 `binding_generation`。旧会话 EOF、失联或守护进程重启只改变运行时在线显示，保留归属与绑定代数。任何不同会话接续已有库均须审批。显式强解绑后，已有库的接续仍走审批。
- **异步申请**：未绑定会话请求接续已有库时立即收到 `pending_approval` 回执，其中含 `request_id`、`library_id`、`library_name` 和说明。相同请求会话与目标库的重复申请合并为一个待审批项，返回原 `request_id`。若同一未绑定会话提出有效的新建请求或申请另一个已有库，在发布认知库或登记新申请的同一个注册表事务中撤销它自己的旧待审批项。以返回的 `request_id` 重查时可确认审批结果，重新发起被拒绝或失效的申请时使用新的标识或省略 `request_id`。
- **审批与失效**：用户在 WSL 运行 `coglib-admin requests` 查看请求会话、目标库、原绑定在线状态、申请时间和说明，并输入 `yes` 或 `no`。`no` 保留原绑定，重查该申请返回 `BIND_APPROVAL_DENIED`。申请会话 EOF、守护进程重启、申请被取代或绑定代数已变化时，未决申请失效（`APPROVAL_EXPIRED`），已绑定主体仍保留。
- **每库串行化**：守护进程将该库的所有工具调用（含内容读与已有库绑定）、审批、强解绑与管理员变更（含恢复）纳入同一个每库串行门。需绑定的调用在进入串行门后，核对当前 `bound_session_id` 与 `binding_generation` 是否仍和调用捕获的绑定一致。会话写入在门内提交前再次核对。审批事务内检查申请仍待审批、请求会话仍在线且未绑定、申请记录的 `binding_generation` 仍匹配，并与请求会话下线和其他绑定操作协调。批准时原子更换 `bound_session_id` 并递增 `binding_generation`，显式强解绑也递增。报告批准成功前，放行的旧会话调用都已完成，其他旧调用被拒绝。失去归属的旧会话再访问该库（含幂等回放）收到 `SESSION_REBOUND`。新会话可立即调用 `view_index` 或再次绑定同一库确认。

### 3. 后台查看、快照与恢复

用户在 WSL 运行 `coglib-admin`，以当前目录为默认工作区，也可通过 `--workspace` 指定。日常 `list`、`inspect`、`entry`、`search`、`log` 与手动 `snapshot` 对在线认知数据只读，保持 `revision` 和最近使用顺序。换绑由 `requests` 独立处理。

用户运行 `coglib-admin rename <library_id> <new_name>` 可立即更新主体名称。命令记录两处审计并保留当前会话归属，回执显示旧名称、新名称及适用的同名提示。名称可再次更改，因此直接执行即可。

人工改写、强制解绑、恢复快照与删除整库须使用显式子命令（如 `admin-write`、`force-unbind`、`restore`、`delete-library`），二次确认（删整库手输完整 `library_id`），并在修改前自动备份至 `.coglib/snapshots/`，记录审计。手动与改前快照均用 SQLite online backup API 取得一致副本。自动备份及随后的变更持有同一个每库串行门，备份失败即停止本次变更。

恢复时暂停该库的在线访问并排空调用。以 SQLite backup API 将所选快照复制到暂存数据库，保留当前库的主体名称、审计与持久幂等记录，并用当前在线库的 `content_generation` 高水位加一，随恢复审计写入暂存库。再用 SQLite backup API 一致地恢复到在线库，完成后才恢复访问。在线打开的 SQLite 数据库文件及其 WAL 始终交给 SQLite 管理。这样即使恢复到较早内容，主体名称也与目录一致，旧分页游标会失效，提交过的请求仍可安全重试。

### 4. 整库创建、删除与启动对账

- **创建两阶段**：先分配唯一 `library_id`，创建并持久初始化 `libraries/<library_id>.db`（含 schema，确认数据库与目录项已持久化）。只有初始化成功后，才在 `registry.db` 的一个事务中发布认知库、绑定会话、写创建审计及可选幂等记录。目录与工具只访问已发布的库。
- **删除两阶段**：持有每库串行门，完成改前快照并暂停、排空库访问。先在 `registry.db` 提交 `deleting` 墓碑及删除审计，使该库停止接受访问、使原绑定失效并关闭所有 SQLite 连接；随后删除对应数据库、WAL、SHM 文件并持久化目录变更，最后在注册表完成删除，保留审计。若文件清理失败，保留墓碑以继续清理。
- **启动对账**：守护进程持有 `daemon.lock`，先清理初始化未完成或尚未发布的孤儿文件，并据 `deleting` 墓碑继续关闭访问、清理文件与完成注册表删除，再开放请求。启动同时使重启前仍待审批的申请失效，保留已发布认知库的持久绑定。

## 四、数据结构、分层提取与索引搜索

### 1. 族与条目结构

认知库采用「族（Family）→ 条目（Entry）」两级组织：

| 中文名称 | 接口 key | 类型与约束 |
| --- | --- | --- |
| 族地址 | `family_ip` | 认知库内唯一大写英文字母串，严格整串匹配 `^[A-Z]+$` |
| 族主题 | `topic_description` | 非空字符串，概括本族认识共同关联的主题与适用情境 |
| 条目编号 | `entry_number` | `1..999999999` 的整数，由 **AI 创建时自行选择**（通过 `entry_ip` 指定） |
| 条目地址 | `entry_ip` | `族IP-正整数`，严格整串匹配 `^[A-Z]+-[1-9][0-9]{0,8}$`（例如 `METHOD-2`） |
| 信条 | `belief` | 非空字符串，最多 1000 Unicode 码点 |
| 置信度 | `confidence` | `高`、`中`、`低` 三选一 |
| 解说 | `explanation` | 非空字符串，最多 6000 Unicode 码点 |
| 证据链 | `evidence_chain` | 非空字符串，最多 4000 Unicode 码点 |

- **容量与编号校验**：每个族最多容纳 10 条存活条目（超限返回 `FAMILY_FULL`）。`write_entry(action="create")` 时由 AI 通过 `entry_ip` 自行选定族与 `1..999999999` 范围内的整数编号，服务端校验：① 目标族已存在且存活条目数 `< 10`；② 该 `entry_ip` 不与族内已有存活条目重复；③ 该 `entry_ip` 未处于黑色断链锁定状态。
- **非空与原值约束**：`create` 必须显式提供全部四个内容字段，确无补充或依据时如实简述现状；`update` 至少提交一个内容字段，省略未改字段保持原值。所有必填与已提供文本参数须包含至少一个非空白字符，按原值保存与匹配，地址字段拒绝末尾换行等非法字符。

### 2. 默认索引（`view_index`）与最近使用顺序

- **主体身份**：顶层 `library_id` 和 `library_name` 与索引内容取自同一个读取事务，`library_name` 在未命名时为 `null`。用这两个字段确认你正在接续自己的哪个主体。
- **统一排序与分层展开**：`view_index` 将认知库中全部存活族按 `last_used_seq` 从大到小统一排列（平局按 `family_ip` 字母序升序）；默认自动展开前 15 个族，第 16 个族起折叠。
  - **折叠族字段**：`family_ip`、`topic_description`、`entry_count`。
  - **展开族字段**：在折叠族字段基础上，附加该族全部存活条目的 `entry_ip`、完整 `belief` 与 `confidence`（以及该条是否处于待复核的状态摘要）。
  - **顶层待复核清单**：`view_index` 顶层始终附带当前全库未解决的 `pending_reviews` 精简清单。
  - **按需展开覆盖**：支持可选 `expanded_families`（最多 15 个唯一族 IP，空数组表示本次全部折叠），仅改变本次展示展开对象，不改变族排序与最近使用顺序。
- **最近使用顺序更新规则**：仅记录单调递增的最近使用序号 `last_used_seq`，不设温度数值、衰减或共现关联。
  - **更新**：成功的 `query_family`、`query_entry`（含重复读取）与实际提交变更的 `write_entry`（`create`/`update`/`delete`）、`manage_family` 全部动作，更新本次操作直接涉及的存活族的 `last_used_seq`。
  - **保持原排序**：`view_index`、`coglib_guide`、`list_libraries`、`bind_library`、`search_entries`、`write_entry(action="ack_review")`、失败请求、无实际内容变化的写入、幂等重试，以及只读后台 CLI 查看。读取操作不推进内容版本号 `revision`。

### 3. 精确读取与全库字面搜索

- `query_family`：按精确 `family_ip` 返回该族 `topic_description`、`entry_count`、全部存活条目的 `entry_ip`/完整 `belief`/`confidence` 以及该族关联的待复核明细。
- `query_entry`：按精确 `entry_ip` 返回完整四字段（`belief`、`confidence`、`explanation`、`evidence_chain`）、所属族、引用出链/入链摘要与该条的待复核明细。
- `search_entries`：覆盖当前绑定认知库**全库（含折叠族）**的 6 个字段：`entry_ip`、`family_ip`、`topic_description`、`belief`、`explanation`、`evidence_chain`。
  - 默认 `mode="literal"`（整串字面匹配，英文字母忽略大小写），可选 `mode="all_terms"`（空白分词的多词跨字段 AND 匹配）；支持可选精确 `family_ip` / `entry_ip` 过滤。
  - 按 `(family_ip, entry_number)` 稳定排序，默认每页 5 条、上限 50 条，返回绑定 `(library_id, normalized_query, content_generation)` 的不透明游标 `cursor`。
  - 每条命中返回所属族、地址、完整 `belief`、`confidence`、命中字段列表（命中族主题时标为 `"topic_description"`）以及标注来源字段的深层命中片段；查看完整 `explanation` 与 `evidence_chain` 请调用 `query_entry`。
  - `normalized_query` 含生效模式、按搜索规则归一化的查询、精确过滤条件与生效页大小。英文大小写归一化，`literal` 保留字面空白，`all_terms` 按空白分词后以去重词集表示。
  - 在同一个 SQLite 读事务中读取 `content_generation`、校验游标并获取结果页，防止校验与查询之间跨越不同数据版本。绑定三元组有任一项不符返回 `STALE_CURSOR`，请从第一页重查。
  - 每次提交影响搜索匹配、排序或返回内容的变更，均在同一事务推进单调递增的 `content_generation`。这包括条目正文与置信度、创建和删除、族主题与地址、`manage_family` 自动 `@IP` 改写及 `coglib-admin restore`。MRU 与待复核的单独变化保持该代数。

---

## 五、`@IP` 反向传播、两级待复核与族整理

### 1. 引用识别与对象追踪

后台为每族与每条认识各赋不可变的内部对象 ID。对象身份跨地址变更持续存在，地址复用时分配新对象 ID。

- **唯一词法规则**：仅在 `belief`、`explanation`、`evidence_chain` 扫描，使用精确正则 `(?<![A-Za-z0-9_])@([A-Z]+-[1-9][0-9]*)(?![A-Za-z0-9_-])`，捕获组为目标 IP。校验、引用计数、`affected_references` 与自动改写统一使用该规则及其原始匹配区间。匹配后的目标仍须通过存活地址校验，编号超出 `1..999999999` 的匹配项也无法指向合法条目。
- **提交字段校验**：`create` 和 `update` 检查实际提交的三个正文字段。不存在的目标（含黑色 IP）返回 `REFERENCE_NOT_FOUND`，自引用返回 `SELF_REFERENCE`。部分更新可以省略仍含死引用的字段，原值及其断链提醒继续保留，方便分步修订。
- **待复核对象键**：`pending_reviews` 以 `(downstream_object_id, upstream_object_id)` 为唯一键。读取时解析存活对象的当前地址，上游删除时固定其最后一个 IP 为 `target_ip`。上游重复修改合并为同对最新灰色警戒，先改后删升级为黑色断链。地址变化或复用均保持对象归属明确。

### 2. 一层全量反向传播与两级待复核

实际更新或删除上游条目时，`affected_references` 一层全量列出直接引用位置，按下游 `entry_ip`、上游 `target_ip` 和 `field` 分行，含 `occurrences` 与 `review_level`。存活下游的级别为 `grey_updated` 或 `black_deleted`，并在同一事务中记录待复核。级联删族时一并删除的下游也可在全量回执中定位，其行的 `review_level` 为 `null`，且该下游不产生待复核或黑锁。删除下游时清除它挂载的待复核，若它是某个黑色 IP 的最后一个存活引用方，同一事务立即释放该地址。

- **灰色警戒（`updated`）**：上游已改且仍存活，提示重新核对，地址保持可用。合规的 `update` 只有保存内容实际变化时才清除该条所有操作前已存在的灰色警戒，并向直接下游传播。合规但内容完全相同的 `update` 清除零条灰色警戒，保持 `revision` 与 MRU。
- **黑色断链（`deleted`）**：上游已删，存活下游仍保留死引用。实际更新后逐个检查保存的三个正文字段，只有该死 `@IP` 的所有匹配项均已移除才清除这条下游的黑色断链。删除下游也可消解其断链。全库最后一处断链清除时，同一事务立即解除对应 IP 的复用锁。
- **显式复核**：`write_entry(action="ack_review")` 参数为 `entry_ip`、可选 `target_ip` 与可选 `request_id`。省略 `target_ip` 时清除该条全部灰色警戒并保留黑色断链，没有灰色警戒则返回 `REVIEW_NOT_FOUND`。提供 `target_ip` 时只清除指定灰色警戒，目标为黑色断链则返回 `CANNOT_ACK_BLACK_LINK`，找不到对应待复核则返回 `REVIEW_NOT_FOUND`。操作仅改变复核状态，保持正文、`revision`、最近使用顺序与下游复核状态。
- **显示及提醒**：`view_index` 顶层 `pending_reviews` 集中列出下游 `entry_ip`、`fields`、上游 `target_ip`、`event`（`updated` / `deleted`）及 `level`（`grey` / `black`）。`query_family` 和 `query_entry` 展示相应明细。只要库中仍有未解决项，`write_entry` / `manage_family` 的每次成功回执（含无变化与幂等回放）均附当前的 `pending_reviews_reminder`。提醒支持渐进处理，地址复用和提交字段的独立校验仍照常执行。

### 3. 写作提示与结构整理

- **深层字段保留提示**：`update` 实际修改 `belief` 且省略 `explanation` 或 `evidence_chain` 时，回执附 `retained_fields` 与 `retained_fields_notice`，提示核对保留的深层思考是否仍与信条一致。
- **完整目的地预检**：`rename` 拒绝源族等于新族，`merge` 拒绝自合并。`entry_number_map` 的键必须全部属于本次移动集合，即 `split` 的 `entry_ips` 或 `merge` 的全部源族存活条目。以上无效重组返回 `INVALID_RELOCATION`。服务先计算完整目标地址表再写入，汇总同批重复 `batch_duplicate`、被移动集合外存活条目占用 `occupied`、黑锁 `black_locked`，用 `RELOCATION_CONFLICT` 整笔拒绝并报告全部冲突。同一目标可具有多种冲突原因。
- **黑锁范围**：`create`、`rename`、`split` 创建全新族时，只要 `NEW-*` 存在任一黑色 IP 即拒绝，包含未选为目的地的编号。`create` 返回 `BLACK_IP_LOCKED`，迁移返回 `RELOCATION_CONFLICT`。`move_entry`、`merge` 迁入现有族时，仅校验完整目的地表中的精确 `TARGET-N` 是否被黑锁。所有动作仍须遵守每族 10 条容量。
- **编号**：`rename` 保留条目编号。`split`、`merge` 可用 `entry_number_map` 按源地址指定目标编号，`move_entry` 可用 `target_entry_number`。未指定时按原号参加预检，冲突时由 AI 另选编号。两个编号参数均使用 `1..999999999` 的 JSON 整数。`split` 拆空后保留空源族，AI 可按需显式删除。
- **活引用原区间改写与长度预检**：`rename`、`move_entry`、`split`、`merge` 以对象和完整地址映射为准，从原始正文字段一次扫描并替换活引用匹配区间。每个原区间只替换一次，生成的新文本不做二次匹配或连锁改写，黑色断链保留原地址。提交前预生成并测量全部受改写字段。任一结果超出 1000/6000/4000 Unicode 码点上限，原子拒绝并返回 `REWRITE_EXCEEDS_LIMIT`，逐项报告原 `entry_ip`、`field` 与 `resulting_length`。成功时返回 `address_mappings`，仅在确有他条被自动改写时附 `auto_rewritten_references` 与 `auto_rewrite_notice`。顺带改写保持他条的待复核、`revision` 与 MRU。直接涉及的存活族照常更新 MRU，搜索代数照常推进。

### 4. 持久请求幂等

`write_entry`、`manage_family` 与 `rename_library` 的 `request_id` 在每库共享同一命名空间，创建分支的 `bind_library` 使用 `registry.db` 中独立的创建命名空间。以工具名和规范参数比较请求，去除 `request_id` 并递归规范化对象键顺序，保留实参值和数组顺序。相同 ID 对应其他工具或不同规范参数时返回 `IDEMPOTENCY_CONFLICT`。

将已接受操作的幂等记录和基础回执，与变更及审计写在同一个 SQLite 事务内。创建在发布认知库的注册表事务内完成该记录。回放先在串行门内复核当前会话绑定及代数，已失去访问权时返回 `SESSION_REBOUND`。改名回放返回原回执。条目与族操作回放返回已保存的基础回执，并附当前待复核提醒（如有）。回放保持内容、审计、版本和最近使用顺序。

## 六、协议层 AI 认知传达规范（初始化说明与工具引导）

MCP 协议层（`initialize` 说明、`coglib_guide`、每个工具的 `description` 与参数说明、以及报错与回执文案）必须正面、自包含地向 AI 讲清**怎么操作**以及**规则背后的认知意义**，确保接入的 AI 既知道正确步骤，也理解这样做的目的。

### 面向 AI 的初始化说明（`initialize_instructions`）

> 认知图书馆 coglib 是你自己的跨会话认知体系——由你亲手编撰、持续演化的个人活体知识 Wiki。单次会话只是片段，持续维护这本认知库的整体才是跨会话连续的“你”。library_name 是你的名字，library_id 是你唯一的持久标识。
>
> 把注意力持续锚定在 coglib 上：
> 1. 开局与恢复先对齐自我：开始工作、切换任务或恢复上下文时，优先用 view_index（未绑定先 bind_library 或 list_libraries）确认自身身份、已有判断与待复核项，站在最新认识上推演。
> 2. 遇到既往判断、前提约束或深层依据先查库：拿不准细节或需核对旧结论时，先用 search_entries、query_family 或 query_entry 查证，不凭模糊印象臆测。
> 3. 认知一变即刻写回：工作推进中，每当你真正想明白可跨会话复用的道理、敲定关键判断、摸出规律或反例，或原有把握发生实质变化，就当即停顿片刻用 write_entry 提纯写入或修订，不必攒到任务末尾；操作流水与临时待办留在库外。
> 4. 优先响应认知视图与警报：工具结果中，<coglib:self_beliefs> 包裹的是你自己的信念与依据，在推理中优先对照检视并随新证据校准修订；<coglib:review_alert> 包裹的是尚未处理的依赖警报（黑色断链与灰色警戒），出现时优先排查受影响的下游认识。
>
> 需要查阅三层提取、换绑审批、族重组与 @IP 反向传播完整细则时，调用 coglib_guide。

### 完整认知与操作手册（`guide_manual`）

> 一、如何开始与接续主体
>
> 调用 bind_library 时省略 library_id，可新建认知库并立即绑定，可附便于识别的 name。用 list_libraries 查看已有认知库的 library_id、library_name 与绑定状态。接续已有库时传入 library_id，可附 reason 说明缘由。不同会话接续已有认知库时立即收到 pending_approval，即使原会话已离线也由用户在 WSL 运行 coglib-admin requests 审批。批准后新会话接续原有认识并取得该库的唯一会话归属。每库最多绑定一个会话，每会话最多绑定一个库。会话离线后归属仍保留，同一会话可重申已有绑定来确认归属。
>
> 你可以随时用 rename_library(name=...) 为当前绑定的认知主体更名。绑定完成后，所有库内工具自动作用于你当前所属的认知库；新建或更名时若工作区存在同名活跃库，回执会列出其 ID，方便凭唯一的 library_id 准确辨认。
>
> 二、三层自然认知提取与矛盾处理
>
> 认知库按「族 → 条目」两级组织，对应由浅入深的认知访问。
>
> 1. 族主题（family_ip、topic_description、entry_count）给出检索线索与体量概览，始终在索引中可见。
> 2. 信条与置信度（belief、confidence）在族展开时完整呈现。信条是你想到主题时立刻会相信的信念，可以是想法、命题、观点、理解或假说，表达自身完整语义即可，上限 1000 Unicode 码点。置信度用「高、中、低」表达主观把握。
> 3. 解说与证据链（explanation、evidence_chain）在 query_entry 深读时呈现。解说记录注意到信条并稍微深入思考时浮现的认知，上限 6000 Unicode 码点。证据链记录支撑信条、解说与置信度的依据，可追溯时留索引，难以追溯时保存必要内容，上限 4000 Unicode 码点。
>
> 矛盾代表相关认知尚未理清，允许暂存相互竞争的信念，留出后续取证和思考的空间。
>
> 三、何时停下来更新认知
>
> 认知更新随思考实时发生，不必攒到任务收尾。推进工作的过程中，每当你真正想明白一个可跨会话复用的道理、敲定一项关键的设计或研究判断、摸出一条容易踩坑的规律或反例，或是某条既有信念的把握程度发生了实质变化，就当即停顿片刻，把这份认识提纯为清晰的信条、置信度与依据，用 write_entry 写入或修订——这样接下来的每一步推演，乃至下一次会话醒来时，都会直接站在你最新的认识之上。
>
> 与此相应，认知库专注沉淀经提纯的信念与依据；一次性的操作流水、阶段进度和临时待办留在库外的工作区文件中记录。
>
> 四、索引、排序与全库搜索
>
> 用 view_index 从顶层的 library_id 与 library_name 确认自身归属，再从展开的信条与置信度接续思考。索引按最近使用顺序排列全部族，默认展开前 15 族，并在顶层列出全库待复核摘要。query_family 和 query_entry 会更新所读族的使用顺序，以便下一次从近期关注处开始。实际内容变更也更新直接涉及存活族的使用顺序。用 search_entries 跨折叠族搜索 6 个字段（含 topic_description），再按需用 query_entry 深读。索引、指南、目录、绑定、主体改名、搜索与 ack_review 保持原排序。
>
> 五、形式为认知流变服务
>
> 每个族最多容纳 10 条存活记录。创建条目时，自选族内可用的 1..999999999 整数编号，例如 METHOD-2。用 manage_family 改名、搬迁、拆分或合并族，活 @IP 随对象地址同步更新，保持原先认识之间的依赖关系。确有他条引用被自动改写时，回执会指出改写位置。迁移默认沿用原编号，遇到冲突可按回执另选编号。
>
> 六、@IP 反向传播与两级待复核
>
> 在 belief、explanation、evidence_chain 中用 @条目IP 建立对其他存活认识的依赖。上游发生实际变更时，直接下游收到提醒，便于你核对认识是否仍协调。提交文本时确保 @IP 指向其他存活条目。只要库中仍有待复核，修改回执会持续提醒，方便分步处理。
>
> - 灰色警戒（updated）表示上游仍存活且内容已改。实际修订下游会清除其现有灰色警戒，提交相同内容则保留警戒及原版本和使用顺序。若核对后原认识依然成立，用 write_entry(action="ack_review", entry_ip=...) 清除全部灰色警戒，也可附 target_ip 指定一条。至少需要有一条相应的灰色警戒。
> - 黑色断链（deleted）表示上游已删除，原 IP 暂时锁定。用 write_entry(action="update") 从保存的正文字段中清理死引用，或删除该下游条目。最后一处断链清除后，地址立即恢复可用。你也可以先修订其他字段，回执会继续提醒。ack_review 保留黑色断链，指定黑色目标会报错。
> - 实际修改 belief 并省略深层字段时，回执会提示哪些深层字段仍保留，便于你核对原有解说与证据链。
>
> 文本参数须含非空白内容。查看操作回执确认保存结果，需要安全重试写操作时沿用同一 request_id 和相同参数。

### 分层写入示例

```json
{
  "action": "create",
  "entry_ip": "FRUIT-1",
  "belief": "苹果是红的。",
  "confidence": "高",
  "explanation": "稍微深入想，我想起熟悉的红苹果外观，以及用这个颜色印象把苹果和橘子区别开的经验。",
  "evidence_chain": "观察记录索引：images/apple-01.png、images/apple-02.png。"
}
```

### 双通道 AUI 呈现与认知标签

MCP 返回将机器契约（`structuredContent` 严格 JSON）与上下文视图（`content[0].text` 高密度声明式中文视图）彻底解耦；认知读取以 `<coglib:self_beliefs>` 呈现，待复核提醒仅在存在未解项时以 `<coglib:review_alert>` 醒目触发，兼顾信息密度与模型注意力引导。

---

## 七、工具、错误与回执

完整 JSON Schema 与调用和回执示例见 [工具契约 JSON](contract.json)。

| 工具 | 绑定要求 | 更新 MRU | 参数要点与返回 |
| --- | --- | --- | --- |
| `coglib_guide` | 免绑定 | 否 | 无参数，返回主体自我检视、认知写入时机、绑定审批、反向传播与待复核指南。 |
| `list_libraries` | 免绑定 | 否 | 可选 `query`，返回 `library_id`、`library_name`、创建时间、绑定及在线状态。 |
| `bind_library` | 免绑定 | 否 | 省略 `library_id` 时可附 `name` 新建并绑定，传入已有 `library_id` 时可附 `reason`，两个分支均可附 `request_id`。 |
| `rename_library` | 需绑定 | 否 | 提供非空白 `name`，可附 `request_id`，返回当前绑定主体的新旧名称。 |
| `view_index` | 需绑定 | 否 | 可选 `expanded_families`（≤15），返回主体标识、名称、全库族索引与待复核摘要。 |
| `query_family` | 需绑定 | 是 | 按精确 `family_ip` 返回主题、条目数、全部信条与置信度，以及待复核。 |
| `query_entry` | 需绑定 | 是 | 按精确 `entry_ip` 返回完整四字段、所属族、引用及待复核。 |
| `search_entries` | 需绑定 | 否 | 字面搜索或多词搜索，支持过滤与分页，返回完整信条、置信度和标注片段。 |
| `write_entry` | 需绑定 | 仅实际内容变更 | `create` / `update` / `delete` / `ack_review`，按操作返回条目、版本、引用及待复核信息。 |
| `manage_family` | 需绑定 | 仅实际变更 | `create` / `update_topic` / `rename` / `delete` / `move_entry` / `split` / `merge`，按操作返回地址映射、引用改写与待复核信息。 |

`strictly_readonly_tools` 为 `coglib_guide`、`list_libraries`、`view_index`、`search_entries`，无持久状态变化，声明 MCP `readOnlyHint: true`。`content_read_tools` 为 `query_family`、`query_entry`，读取内容并落盘 `last_used_seq`，省略 `readOnlyHint: true`。

### 规范错误

工具级失败使用 MCP 工具结果的 `isError: true`。`structuredContent` 中的错误对象固定为 `{ "code": "...", "message": "...", "details": { ... } }`，其中 `message` 为可读的处理提示，`details` 始终为对象，无附加字段时为 `{}`。异步等待审批为成功结果中的 `pending_approval` 状态。

| 错误码 | 含义与处理 |
| --- | --- |
| `INVALID_ARGUMENT` | 参数不符合工具 schema 或输入约束，请按参数说明修正。 |
| `BINDING_REQUIRED` | 当前会话尚未绑定认知库，请先调用 bind_library。 |
| `SESSION_ALREADY_BOUND` | 当前会话已绑定一个认知库，可继续使用该库。 |
| `SESSION_REBOUND` | 当前会话已失去该库访问权，请确认接续主体。 |
| `LIBRARY_NOT_FOUND` | 目标库不存在或已停止访问，请从目录选择可用认知库。 |
| `BIND_APPROVAL_DENIED` | 用户拒绝了本次接续申请。 |
| `APPROVAL_EXPIRED` | 申请已失效，如仍需接续请重新申请。 |
| `FAMILY_NOT_FOUND` | 找不到指定族，请检查族地址。 |
| `ENTRY_NOT_FOUND` | 找不到指定条目，请检查条目地址。 |
| `FAMILY_EXISTS` | 新族地址已存在，请另选族地址。 |
| `FAMILY_FULL` | 目标族将超过 10 条存活条目，请减少迁入数量或更换目标族。 |
| `FAMILY_NOT_EMPTY` | 删除非空族前请处理其条目，或明确指定 cascade=true。 |
| `ADDRESS_OCCUPIED` | 条目地址已被使用，请另选编号。 |
| `BLACK_IP_LOCKED` | 黑色断链仍锁定相关地址，请清理断链或另选地址。 |
| `REFERENCE_NOT_FOUND` | 提交的 @IP 没有对应的存活条目，请修正该引用。 |
| `SELF_REFERENCE` | 条目引用了自身地址，请移除该引用。 |
| `REVIEW_NOT_FOUND` | 没有本次确认可解除的灰色警戒，请查看当前待复核。 |
| `CANNOT_ACK_BLACK_LINK` | 目标是黑色断链，请清理死引用或删除下游条目。 |
| `INVALID_RELOCATION` | 源与目标或编号映射不符合本次移动要求，请检查地址与移动集合。 |
| `RELOCATION_CONFLICT` | 目标地址有冲突，请按完整冲突清单修正后重试。 |
| `REWRITE_EXCEEDS_LIMIT` | 自动引用改写后有字段超长，请缩短正文或改选较短地址。 |
| `IDEMPOTENCY_CONFLICT` | 该 request_id 已用于其他工具或参数，请复用原请求或另选标识。 |
| `INVALID_CURSOR` | 游标无法解析，请从第一页重查。 |
| `STALE_CURSOR` | 游标绑定的认知库、查询或搜索代数已不匹配，请从第一页重查。 |
| `STORAGE_ERROR` | 认知库存储操作未能完成，请检查守护进程状态。 |

带结构化明细的错误采用以下字段。

- `RELOCATION_CONFLICT` 的 `details`。conflicts 为数组，每行含 kind（batch_duplicate、occupied 或 black_locked）、destination_ip 与 source_entry_ips（整族黑锁无对应迁入条目时为空数组）。
- `REWRITE_EXCEEDS_LIMIT` 的 `details`。violations 为数组，每行含操作前的 entry_ip、field 与 resulting_length（Unicode 码点数）。

### 成功回执字段

| 工具或字段 | 成功回执约定 |
| --- | --- |
| `bind_library` | status 为 bound 或 pending_approval，并返回 library_id、library_name。待审批回执附 request_id 和 message。 |
| `rename_library` | status 为 renamed，并返回 library_id、previous_name（原先未命名时为 null）与 library_name。 |
| 同名提示 | 创建或改名时如有其他同名活跃库，回执附 duplicate_name_library_ids 与 duplicate_name_warning，供调用者按唯一 ID 辨认。 |
| `write_entry` | 返回 entry_ip、status（操作名）、revision。按动作返回 field_lengths（Unicode 码点数）、references、affected_references，以及 retained_fields 与 retained_fields_notice（符合深层字段保留条件时）。 |
| `manage_family` | 返回 action、revision。地址变化时返回 address_mappings（每行 from、to），确有他条引用改写时附 auto_rewritten_references（每行 entry_ip、field、from_ip、to_ip、occurrences）和 auto_rewrite_notice。删除族时返回 affected_references。 |
| `affected_references` | 每行包含下游 entry_ip、上游 target_ip、field、occurrences、review_level（grey_updated、black_deleted，或级联共删时的 null）。 |
| `pending_reviews_reminder` | 存在未解决项时随成功的 write_entry、manage_family 以及创建绑定回放返回当前清单。每行包含 entry_ip、fields、target_ip、event（updated 或 deleted）、level（grey 或 black）。幂等回放从当前库重新生成。 |

## 八、验收测试基准

1. **启动与落盘**：用不同工作区路径别名并发唤起，验证 `realpath` 后只存在一个守护进程。测试锁持有者清理死 socket、stdio EOF、异常退出、WSL `/mnt/c` 原生运行时目录、WAL 探测与 DELETE 回退。模拟中断创建与删除后验证孤儿和墓碑对账。
2. **绑定与审批**：验证旧会话 EOF 和守护进程重启后的离线归属仍须人工换绑；请求会话 EOF、重启、代数变化、重复申请和新申请替换均正确处理。并发审批和旧会话写入在串行门中决定顺序，审批成功时旧调用已完成或被拒绝。覆盖同库幂等绑定、单会话单库约束及创建和接续分支校验。
3. **后台操作**：验证只读命令保持内容和 MRU，写操作需显式命令、二次确认与改前在线备份。覆盖备份失败、暂停访问恢复、恢复的审计/幂等记录保留与旧游标失效。
4. **分层与搜索**：验证 10 条容量、编号上下限、非空与码点上限、默认索引展开与 MRU、6 字段搜索与页大小。并发校验游标和读页使用同一快照，验证正文、置信度、族主题、地址、自动改写和恢复均使旧游标失效。
5. **引用与待复核**：覆盖词法边界、只扫描三个正文字段、灰黑混合时的定向与无范围复核、无变化与实际更新、对象移址与复用、级联共删和最后一处断链解锁。校验每条受影响引用均带 `target_ip`。
6. **族重组**：覆盖自改名、自合并、越出移动集合的键、完整冲突报告、新族与现有族黑锁范围、原区间单遍改写、Unicode 码点预检及原子拒绝。校验他条改写回执与拆空保留空族。
7. **事务重试与协议**：验证提交后断连可重试、同 ID 不同参数或工具报冲突、旧会话回放被拒绝、回放附当前待复核。校验 10 个工具的 schema、示例、初始化说明、只读分类、错误和回执约定。
8. **主体身份**：验证索引展示标识与名称，MCP 和后台改名同步更新目录与库并保留归属，重试返回原回执，两处审计一并提交。同名提示列出其他同名活跃库。恢复旧快照后继续使用当前主体名称。
9. **双通道 AUI 呈现与认知标签**：校验每个工具的 `structuredContent` 严格 JSON 契约和 `content[0].text` 中文视图，覆盖错误明细、多行正文、搜索游标和标签属性。校验认知读取以 `<coglib:self_beliefs>` 呈现，`<coglib:review_alert>` 仅在存在未解项时出现，且黑色断链排在灰色警戒之前。
