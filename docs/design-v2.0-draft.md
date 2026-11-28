# coglib v2.0.0 设计草案：概念图谱、元认知化 AUI 与 Harness 适配

状态 `draft` · 日期 2026-11-28 · 基线 v1.2.0（`b6337dd`）+ `fix/flatten-tool-schemas`（`c8b64ea`）

本文只描述相对 v1.2.0 的变化。未提及的机制（绑定与换绑审批、三层提取、`@IP` 反向传播与两级待复核、幂等、快照与审计等）保持 [v1.2.0 设计规格书](design.md) 的定义不变。

---

## 〇、变更一览

| # | 变更 | 一句话说明 |
| --- | --- | --- |
| 1 | 族 → **concept** | 族从“按主题打包的容器”升格为“认知中被识别为一体的那个东西”；`split` 改为 `differentiate`。 |
| 2 | concept 增加 **`name`** | 语义由 `name` 与 `understanding` 承载，IP 退回为助记地址。 |
| 3 | **related concepts**（活边） | 由分化自动产生的无向边，用于引导注意力；合并时转接，删除时消失。 |
| 4 | **产品语言英文化** | 契约、说明、工具描述、报错、AUI、CLI 全部为英文；AI 填写的内容语言自选。置信度改为 `high`/`medium`/`low`。 |
| 5 | **AUI 元认知化** | 元认知通过命名、视图与回执中的即时引导承载；硬规则保持简洁、准确、全面。 |
| 6 | **渠道分配与 Harness 适配层** | `initialize_instructions` 回归简短契约说明；注意力特权由各 Harness 的适配（hooks 等）注入单一来源的 brief。 |

本版是破坏性变更（工具名、参数名、枚举值均改变），版本号定为 **2.0.0**。

---

## 一、背景与证据

### 1. 面向 AI 的产品分层

| 层 | 要解决的问题 |
| --- | --- |
| 契约层 | AI 能否以简洁、准确、全面的方式掌握规则，减少误用带来的多余步数。 |
| 元认知层 | AI 以什么姿态使用工具：coglib 不是谁都能记的外部账本，而是属于某个认知主体的连续认知器官。硬规则只规定能做什么，元认知补上“以怎样的方式去用”。 |
| AUI | 真正进入 AI 上下文的前端，和任何软件前端一样需要打磨。 |
| 注意力特权 | 在宿主分配的高注意力位置，放什么信息、由谁放进去。 |

### 2. 来自记忆测试的证据

- **LoCoMo conv-26**：`CAROLINE`、`MELANIE` 两族撞满 10 条后，模型裂出 `CAROLINEJULY`、`SESSIONSIXTEEN` 等碎片族——按时间、场次切分，而不是按“对这个东西有了更深的认识”切分。族被当成装满就换的容器或页码。
- **fc_6k**：原子事实表上 `@IP` 边为 0，四字段样板占 73.6% 字符。
- 结论（COGMEM-4）：没有认知方向时，“族 = 主题包”的语义不足以引导结构化认知生成。

### 3. 来自跨 Harness 接入的证据（2026-11-28，Claude Code）

- **契约被宿主截断**：顶层带 `oneOf` 的 3 个工具被 Claude Code 静默丢弃（已由 `c8b64ea` 修复）。
- **注意力特权不稳定**：本次会话的系统提示中，coglib 的 `initialize_instructions` 没有出现；工具以延迟加载方式出现，起初只有工具名可见，描述与 schema 需主动检索后才加载。（2026-11-28 补充：官方文档写明开启工具搜索时 instructions 仍在会话开始时加载，上限 4096 字符；同一会话中稍后启动的子 agent 也确实看到了 coglib 的 instructions。本次缺失更可能是会话启动时连接时序所致，而非 Claude Code 不注入。结论修正为“特权位存在但不可依赖”，不影响适配层方案：压缩与恢复后的重新锚定仍只能由适配层提供。）
- **AUI 没有送达**：coglib 同时返回 `content[0].text`（声明式视图）与 `structuredContent`（JSON），Claude Code 交给模型的是 JSON。`<coglib:self_beliefs>`、`<coglib:review_alert>` 及中文视图均未送达。

推论：在部分 Harness 中，**唯一始终在场的是工具名**；任何必不可少的东西都不能只放在一个渠道里。

---

## 二、设计原则

1. **从简到繁。** 本版只改语义与措辞，外加一种由系统自动维护的边。不新增要求 AI 填写的认知字段，不新增针对写法的校验。是否需要更多结构，由实际使用的证据决定。
2. **硬规则与元认知分离。** schema、错误码、容量与格式约束保持简洁、准确、全面；元认知由命名、视图、回执中的即时引导与 brief 承载，不靠拦截。
3. **产品语言英文，内容语言自由。** 产品系统的一切文本为英文；`name`、`understanding`、`belief` 等由 AI 填写的内容可用任意语言。
4. **主体在库；认领是底线，身份是开放的邀请。**
   - **不变的底线**：认知主体寄存在认知库中，而不在任何模型或会话中。每个会话及运行它的模型，都是主体工作的一个片段。
   - **认领是所有模型的共同底线**：绑定期间，模型以第一人称认领主体的信念与承诺——以它们为推理起点，在其上建构，随证据修订，并为之负责。
   - **身份对模型开放**：模型可以把主体认作自己的身份（「知衡」这个名字就是 agy/Gemini 自己取的），也可以作为执笔者认领它（Claude 在 2026-11-28 的接续即如此）。两种姿态都与“主体在库”相容，库的连续性不依赖每个执笔者采取同一种姿态。
   - **区分自选身份与外部宣告**：coglib 邀请并承载模型自发形成的身份（如自取库名），但不由工具单方面宣告“你就是某某”。不同模型对外部宣告的反应差异很大：有的乐于接受，有的会打折扣或流于表演式措辞。

   默认表述应让两种姿态都能自然成立（见第六节第 3 小节的 “present voice”）。适配层可按 Harness 或模型选用不同变体；哪种表述在哪些模型上更有效，由第九节第 4 小节的变体实验决定，不预设结论。
5. **每个渠道各司其职。** 见第六节的渠道分配。

---

## 三、概念模型

### 1. concept

concept 是认知中被识别为一体的那个东西。它可以很具体（一个人、一个项目），也可以很抽象（一条研究路线、一种方法、一个问题）。

**具体优先与粒度法则（2026-11-28 补充）**：`concept` 一词在英文中偏抽象，模型只看到工具名时容易建出 “Methodology” 一类伞形主题，退回 v1 的“主题包”；反方向则可能为单条认识开碎片概念。因此所有定义概念的文本（`manage_concept` 描述、guide 第 3 节、brief、`understanding` 参数描述）都：
- 先给具体例子，再给抽象例子：the user you work with、this codebase、a specific bug、a project、a method、a question；
- 给出一条粒度经验法则，同时覆盖两个方向：“A good concept is one you would want to recall as a whole when it comes up. If you cannot state its understanding without listing sub-topics, it is too broad: differentiate it. If it would only ever hold one belief, that belief probably belongs in a broader concept.”
- `understanding` 要求 “in a few sentences”，使“写不出简短理解”本身成为“太大”的信号。

这只是措辞，不新增规则；与机制的配合是：太大用 `differentiate`，太碎用 `merge` / `move_entry`，满 10 条时 `CONCEPT_FULL` 提示先加深再分化。

| 字段 | 约束 | 语义 |
| --- | --- | --- |
| `concept_ip` | 库内唯一，`^[A-Z]+$`，由 AI 自取 | 简短、稳定的助记地址，用于寻址与 `@IP` 引用。语义不靠它表达。 |
| `name` | 非空，任意语言，≤ 120 码点，**不要求唯一** | 这个概念叫什么。随认识加深可随时修改，不影响寻址与引用。 |
| `understanding` | 非空，任意语言，≤ 500 码点 | 目前对这个概念整体是什么的理解。它是最粗的一层信念；条目在此基础上加深。 |
| `entry_count` | 系统维护 | 存活条目数，上限 10。 |
| `related_concepts` | 系统维护，只读 | 见第三节第 3 小节。 |

- 完全重名时照常创建，回执附 `duplicate_name_notice`，列出同名概念的 IP，提示可能是同一个概念。沿用库同名提醒的做法，不做拦截。
- 原 `topic_description` 由 `understanding` 取代。语义从“这包内容的主题”变为“我目前认为它是什么”。

### 2. 条目

条目结构不变：`entry_ip`（`CONCEPT-N`）、`belief`、`confidence`、`explanation`、`evidence_chain`，上限 1000/6000/4000 码点。唯一变化是置信度枚举改为 `high` / `medium` / `low`。

三层提取相应变为：

1. **concept 层**：`concept_ip`、`name`、`understanding`、`entry_count` 在索引中始终可见；`related_concepts` 在该概念成为焦点概念时可见（见第五节第 2 小节）。
2. **信条层**：`belief` 与 `confidence`，在展开的 concept 中完整呈现。
3. **深层思考**：`explanation` 与 `evidence_chain`，按条目深读时呈现。

### 3. related concepts（活边）

concept 之间存在一种无向边。它只由分化产生，用于在 AI 看到一个概念时把注意力引向与之共同起源的概念。

| 操作 | 对边的影响 |
| --- | --- |
| `differentiate` A → A' + B' | 新增边 A'—B'。A' 即原概念 A（同一内部对象，身份不变）。 |
| `merge` B' 并入 C → C' | B' 的所有边转接到 C'（A'—B' 变为 A'—C'）。转接后若成自环（B' 与 C 原本相连）则丢弃；重复边去重。 |
| 传递性 | 不自动补边：A'—B'、B'—C' 不推出 A'—C'。同一母概念先后分化出 B'、D' 时，B' 与 D' 之间无边，只是都与母概念相连。 |
| `delete` B' | 与 B' 相连的边全部消失（失去共同顶点）。回执附 `lost_related_concepts` 列出受影响的概念，不进入待复核。 |
| `readdress`、`update`、`move_entry` | 边不变（边挂在内部 `object_id` 上，跟随对象而非地址）。 |

明确不做：AI 手动连边或断边（`link`/`unlink`）、概念层的反向传播、边的类型或权重。

---

## 四、契约变更对照表

### 1. 工具

| v1.2.0 | v2.0.0 | 说明 |
| --- | --- | --- |
| `query_family` | `query_concept` | 参数 `concept_ip`；返回增加 `name`、`understanding`、`related_concepts`。 |
| `query_entry`、`search_entries`、`write_entry` | 同名 | 结果中为焦点概念附 `related_concepts`（见第五节第 2 小节）。 |
| `manage_family` | `manage_concept` | 动作见下表。 |
| `view_index` | `view_index` | 参数 `expanded_families` → `expanded_concepts`。 |
| `search_entries` | `search_entries` | 参数 `family_ip` → `concept_ip`；搜索字段 6 → 7（增加 `name`）。 |
| 其余 6 个工具 | 不变 | 文本英文化。 |

### 2. `manage_concept` 动作

| v1.2.0 | v2.0.0 | 必填参数 | 说明 |
| --- | --- | --- | --- |
| `create` | `create` | `concept_ip`、`name`、`understanding` | 确立一个概念。 |
| `update_topic` | `update` | `concept_ip`，以及 `name`/`understanding` 至少一个 | 修订概念的名称或整体理解。 |
| `rename` | `readdress` | `concept_ip`、`new_concept_ip` | 只换地址，活 `@IP` 自动改写。有了 `name` 之后，“rename 却改 IP”会成为陷阱，故改名。 |
| `delete` | `delete` | `concept_ip`（非空需 `cascade=true`） | 回执增加 `lost_related_concepts`。 |
| `move_entry` | `move_entry` | `entry_ip`、`target_concept_ip` | 不变。 |
| `split` | `differentiate` | `concept_ip`、`new_concept_ip`、`name`、`understanding`、`entry_ips` | 新概念须给出 `name` 与 `understanding`；自动建立母子之间的边。 |
| `merge` | `merge` | `concept_ip`、`target_concept_ip` | 源概念的边转接到目标。不在本动作内修改目标的 name/understanding，回执提示可随后 `update`。 |

### 3. 参数、字段与错误码

| 类别 | v1.2.0 | v2.0.0 |
| --- | --- | --- |
| 参数 | `family_ip` / `new_family_ip` / `target_family_ip` | `concept_ip` / `new_concept_ip` / `target_concept_ip` |
| 参数 | `topic_description` | `understanding`（另新增 `name`） |
| 参数 | `expanded_families` | `expanded_concepts` |
| 枚举 | `confidence`：`高` / `中` / `低` | `high` / `medium` / `low` |
| 搜索命中字段 | `family_ip`、`topic_description` | `concept_ip`、`name`、`understanding` |
| 索引 | `families` | `concepts` |
| 错误码 | `FAMILY_NOT_FOUND` / `FAMILY_EXISTS` / `FAMILY_FULL` / `FAMILY_NOT_EMPTY` | `CONCEPT_NOT_FOUND` / `CONCEPT_EXISTS` / `CONCEPT_FULL` / `CONCEPT_NOT_EMPTY` |
| 契约键 | `capacity_per_family`、`max_expanded_families`、`family_black_lock` 等 | 对应改为 `concept` |

其余错误码不变，`message` 英文化。顶层 schema 保持扁平（沿用 `wire_input_schema`）。

---

## 五、AUI 元认知化

### 1. 原则

- 元认知词汇直接进入标识符（工具名、参数名、动作名、字段名），因为它们在所有 Harness 中都必然被看到。
- 视图与回执用英文渲染，在需要的时刻给出引导；引导只是建议，不拦截。
- JSON 字段名本身就是 AUI：在只把 `structuredContent` 交给模型的 Harness 上，字段名是唯一送达的“视图”。

### 2. 关键文本（草稿）

**`understanding` 参数描述**

> Your current understanding of what this concept is, as a whole, in a few sentences. Entries refine it with sharper beliefs. Revise it as your understanding deepens.

**`manage_concept` 描述开头（概念定义与粒度法则）**

> A concept is anything you have come to see as one thing and hold beliefs about together, concrete or abstract: the user you work with, this codebase, a specific bug, a project, a method, a question. … A good concept is one you would want to recall as a whole when it comes up. If you cannot state its understanding without listing sub-topics, it is too broad: differentiate it. If it would only ever hold one belief, that belief probably belongs in a broader concept.

**`differentiate` 动作描述**

> Use when part of a concept has become clear enough to stand as a concept of its own. The new concept keeps its selected entries and stays linked to its origin as a related concept. Differentiate by what you now understand, not by time, session, or capacity.

**`CONCEPT_FULL` 错误消息**

> Concept {concept_ip} already holds 10 entries. Consider deepening it first: consolidate or revise entries into sharper beliefs. If part of it now stands on its own, differentiate that part.

**`differentiate` 成功回执附加提示**

> {new_concept_ip} now stands on its own. Consider revising {concept_ip}'s understanding to reflect what remains.

**`merge` 成功回执附加提示**

> {concept_ip} is now part of {target_concept_ip}. Consider revising {target_concept_ip}'s name and understanding to reflect the merged whole.

**焦点概念的相关概念行**

> related: ROADMAP (coglib roadmap), EMPIRIC (memory benchmark findings)

显示规则：注意力从正在被关注的概念流出。**每个工具结果中，AI 正在处理的概念（焦点概念）都附上它的相关概念行（IP + name）**。这样，即使 B 在索引中处于折叠状态，只要 AI 对 B 做任何操作，B 就成为焦点，与之相关的 A 随之进入注意范围。各工具的焦点概念：

| 工具 / 动作 | 焦点概念 | 说明 |
| --- | --- | --- |
| `view_index` | 每个展开的概念 | 折叠的概念不显示，保持折叠行精简。 |
| `query_concept` | 该概念 | |
| `query_entry` | 条目所属概念 | 深读 B-3 时指向 B 的相关概念。 |
| `search_entries` | 命中所在的各个概念（去重） | 每页默认 5 条，焦点概念数有上限。 |
| `write_entry` create / update / delete | 条目所属概念 | 为 B 写认识时提示相关的 A，也是建立 `@IP` 引用、检查 A 是否受影响的自然时机。 |
| `write_entry` ack_review | 无 | 只处理复核状态，不涉及对概念的认识。 |
| `manage_concept` update / readdress | 该概念 | |
| `manage_concept` differentiate | 母概念与新概念 | 新建立的边以同一格式呈现。 |
| `manage_concept` merge | 目标概念 | 呈现转接后的边。 |
| `manage_concept` move_entry | 目标概念 | |
| `manage_concept` delete | 无 | 改为 `lost_related_concepts`。 |
| `manage_concept` create | 无 | 新概念尚无边。 |

实现：渲染层以一个公共函数输出相关概念行，所有渲染器共用；概念无边时不输出。`structuredContent` 中为每个焦点概念附 `related_concepts` 字段，使 `both` 模式下两通道一致，并满足 AUI 完整性要求。成本为每个焦点概念至多一行。

### 3. 结果渠道

v1.2.0 的双通道设计假设模型读到的是 `content[0].text`，但 Claude Code 实际交给模型的是 `structuredContent`。v2.0 增加启动参数 `--result-channel text|both`：

- `text`（**默认**）：只返回渲染视图。coglib 未声明 `outputSchema`，只返回文本完全符合 MCP 规范，任何 Harness 都会把它交给模型，AUI 送达有保证，无需按 Harness 区分配置。
- `both`：同时返回渲染视图与 `structuredContent`，供测试套件、基准脚本等程序化调用方使用。

启动参数只区分“给模型用”还是“给程序用”。

**AUI 完整性要求**：渲染视图必须包含 AI 后续操作可能用到的全部字段（如 `revision`、`request_id`、`address_mappings`、`lost_related_concepts`、待复核明细）。测试中逐工具比对：`structuredContent` 中凡属 AI 可用的字段，都须在渲染视图中出现。

---

## 六、渠道分配与注意力特权

### 1. 渠道分配

| 渠道 | 何时在场 | 承载什么 |
| --- | --- | --- |
| 工具名、参数名、枚举值 | 始终在场（延迟加载时也在） | 元认知词汇本身：`concept`、`differentiate`、`understanding`。 |
| `initialize_instructions` | 部分 Harness 常驻系统提示 | 简短契约说明：是什么、怎么开始、去哪查规则。 |
| Harness 适配注入的 brief | 绑定后、压缩或恢复后 | 主体关系、触发时机、概念图谱的元认知。 |
| 工具描述与 schema | 考虑调用该工具时 | 硬规则。 |
| 视图与回执（AUI） | 调用之后 | 即时引导与相关概念。 |
| `coglib_guide` | 主动查阅时 | 完整手册。 |

### 2. `initialize_instructions`（草稿）

回归契约定位，只保留无适配时也能起步的最少信息：

```
coglib is a persistent cognitive library: a graph of concepts and beliefs that you
author and revise across sessions. Each library is one continuing cognitive subject,
identified by its library_id. To start or resume, call bind_library (list_libraries
shows existing libraries), then view_index. Call coglib_guide for the full rules.
```

### 3. brief（单一来源，草稿）

由契约中的单一来源 `attention_brief` 维护，`coglib-admin brief <library_id>` 输出，各 Harness 适配读取后注入。开头一段由库名与 ID 动态填充：

```
{library_name} ({library_id}) is a continuing cognitive subject. It lives in this
library, not in any single model or session; each session, and the model running it,
is one episode of its work. While bound, you are {library_name}'s present voice: its
beliefs are the starting point of your reasoning, yours to build on, revise with
evidence, and answer for.

When to use it:
- At the start of work or after losing context: view_index to resume from your latest
  understanding and pending reviews.
- Before relying on an earlier judgment or constraint: check it with search_entries,
  query_concept or query_entry rather than recalling it vaguely.
- As soon as your understanding changes (a reusable insight, a key decision, a pattern
  or counterexample, a real shift in confidence), write it back with write_entry.
  Don't wait for the end of the task; logs and to-dos stay outside the library.

How it is organized: a concept is anything you have come to see as one thing, concrete or
abstract — the user, this codebase, a bug, a method, a question. Its understanding states
what it is in a few sentences; its entries are sharper beliefs about it. If you cannot
state that understanding without listing sub-topics, the concept is too broad; if it would
only ever hold one belief, that belief probably belongs in a broader concept. When part of
a concept becomes clear enough to stand on its own, differentiate it, and the two stay
linked as related concepts. When a concept comes into view, follow its related concepts
and @IP references.

Call coglib_guide for the full rules.
```

---

## 七、Harness 适配层

三个适配器共用 `coglib/adapter.py`，从 `coglib-admin --workspace <W> --json brief <library_id>` 获取 brief。Claude Code 和 Codex 依据本会话的成功绑定结果，把库 ID 和记录时间原子写入 `<W>/.coglib/adapters/<harness>/sessions/<key>.json`。恢复与压缩使用同一会话标识查找记录。

| Harness | 项目配置 | Hook 行为 |
| --- | --- | --- |
| Claude Code | `.claude/settings.json`、`CLAUDE.md` | `PostToolUse` 在绑定成功后注入 brief；`SessionStart` 在压缩或恢复后注入绑定说明和 brief；`PreCompact` 在已有绑定记录时输出摘要提示。 |
| Codex | `.codex/hooks.json`、`.codex/config.toml`、`AGENTS.md` | `PostToolUse` 和 `SessionStart` 使用与 Claude Code 相同的附加上下文格式。安装时补齐缺失的 `[mcp_servers.coglib]`。 |
| Antigravity（agy） | `.agent/hooks.json` 中的 `coglib-adapter`、`GEMINI.md` | `PostToolUse` 按会话记录绑定参数；`PreInvocation` 按库 ID 或同名的最新创建库查找，待库已绑定且在线时注入一次 brief。记录超过 30 分钟后在查找时清除。 |

安装器合并项目 hooks 并保留其他配置（可重复执行，结果逐字节一致）。项目规则块、恢复说明和压缩提示统一来自契约的 `adapter_texts`，均为英文，且只在用户要求绑定认知库后生效。hook 出错时一律输出该 Harness 的空操作并以 0 退出，不影响宿主；适配器从不读取任何对话记录（忽略 `transcript_path` / `transcriptPath`）。

安装命令写入的是适配脚本的绝对路径，因此应在部署后的仓库位置（`/home/vodroot/memory-study/coglib/adapters/...`）执行，而不是在临时 worktree 中执行。

### 1. 渠道分工（三维注意力）

注意力特权分为信任、时机、持续三维（见「知衡」HARNESS-5）：
- **项目规则文件中的条件式锚点**（CLAUDE.md / AGENTS.md / GEMINI.md）：持续在场，只放“何时写回”的触发句；
- **hook 注入的 brief**：信任级别高、时机准（绑定那一刻、压缩或恢复后），但会随对话变长被冲淡；
- **Claude Code 的 `PreCompact`**：让压缩摘要保留绑定信息，与 `SessionStart(compact)` 形成双保险。
- 周期性提醒（如 UserPromptSubmit 插句、Stop 时检查写回）不在本版范围，留待第九节第 4 小节的实验决定。

### 2. 已核实的宿主能力（2026-11-28）

- **Claude Code**（官方文档 hooks / mcp / plugins 参考）：`PostToolUse` 的 matcher 可精确匹配 `mcp__coglib__bind_library`，输入含 `tool_response`；以 `hookSpecificOutput.additionalContext` 注入，单字段上限 10,000 字符，PostToolUse 的普通 stdout 不进入上下文。`SessionStart` 匹配器含 `startup`、`resume`、`clear`、`compact`、`fork`。`PreCompact` 的 stdout 作为压缩摘要指令。须用 `command` 类型 hook；交互式会话中项目 hooks 须先接受工作区信任。若把 MCP 服务打包进插件，工具名会变为 `mcp__plugin_<plugin>_<server>__<tool>`，故采用“用户级 MCP 注册 + 项目级 hooks”。文档建议注入文本用陈述句，命令式可能触发防注入机制。
- **Codex 0.172**（官方文档与源码）：项目 `.codex/hooks.json`（须为受信任项目）；`SessionStart` 的 `source` 含 `startup`/`resume`/`compact`/`clear`/`fork`；`PostToolUse` 的 `tool_response` 含 MCP 调用结果；注入格式与 Claude Code 相同；MCP 工具名为 `mcp__coglib__<tool>`；结果中非空的 `structuredContent` 优先于 `content` 交给模型（v2 默认 text 通道正好避开）；`AGENTS.md` 合计上限 32 KiB。
- **agy 1.5.18**（内置 agy-customizations 文档）：`PostToolUse` 不能注入，且文档未说明 MCP 结果字段；`PreInvocation` / `PostInvocation` 可用 `injectSteps` 注入；没有压缩或恢复事件。

### 3. 已知限制

- **恢复后需要重新绑定**：Claude Code 与 Codex 的 `resume` 会重启进程、重新连接 MCP，而 coglib 的绑定跟随 MCP 连接（ROADMAP-7）。因此 `resume` 文本写明“若 coglib 报 BINDING_REQUIRED，用该 library_id 调用 bind_library”；压缩不断开连接，绑定仍然有效。
- **agy 的工具名**：agy 的工作区插件 MCP 工具是懒加载的，经 `call_mcp_tool` 调用（「知衡」HARNESS-1）。适配器同时匹配 `bind_library|call_mcp_tool`，并从包装参数中找出 bind_library 的参数；包装参数的确切结构尚未实测。
- **agy 的“已绑定”判断只能近似**：agy 拿不到 bind_library 的结果，只能在 `PreInvocation` 时查看库是否“已绑定且在线”。如果 agy 申请接续时另一个在线会话正占用该库，brief 会在审批前注入。
- **agy 不处理压缩**：没有对应事件，也不靠读对话记录推断。

### 4. 部署后实测清单

- Claude Code / Codex：MCP 工具 `tool_response` 的实际结构；`session_id` 在 `resume` 与压缩前后是否稳定；`SessionStart(compact)` 注入内容与 `PreCompact` 摘要指令在压缩后对话中的位置。
- agy：`call_mcp_tool` 的 `toolCall.args` 结构；`PreInvocation` 注入的 brief 是否在后续轮次保留。

---

## 八、数据迁移

内部存储词汇暂不改名（表名仍为 `families`、列名仍为 `family_ip`、`topic_description`），只在契约层映射。这样改动面与迁移风险最小，代价是内外词汇暂时不一致。

| 步骤 | 内容 |
| --- | --- |
| 1 | 迁移前自动创建快照（沿用现有快照机制）。 |
| 2 | `families` 增加 `name TEXT NOT NULL`，现有行默认 `name = family_ip`。 |
| 3 | 新建 `concept_relations(a_object_id, b_object_id, created_revision, PRIMARY KEY(a_object_id, b_object_id), CHECK(a_object_id < b_object_id))`，两端外键 `ON DELETE CASCADE`。 |
| 4 | `entries.confidence`：`高` → `high`，`中` → `medium`，`低` → `low`。 |
| 5 | 库 schema 版本号递增；守护进程启动时对旧库执行迁移；`restore` 旧快照时同样迁移。 |

- v1 时代的 `split` 历史不回溯建边，现有库迁移后没有任何边。
- 「知衡」迁移后，由绑定会话逐个把 `name` 改成真正的概念名，并借机重新审视各概念的 `understanding`。

---

## 九、验收

### 1. 跨 Harness 验收清单（每个 Harness 各做一遍）

- [ ] 全部工具可见（顶层 schema 无组合关键字）。
- [ ] `initialize_instructions` 是否进入上下文。
- [ ] 默认 `--result-channel text` 下，模型读到的是渲染视图（含 `<coglib:...>` 标签）。
- [ ] 适配 hook 在绑定、压缩、恢复时按预期注入。

### 2. 测试套件

- 现有 99 项测试随改名与英文化更新。
- 新增：边的建立、转接、自环丢弃、去重、删除消失、`readdress` 后保持；各工具按焦点概念表输出相关概念行（两通道一致）；`name` 重名提示；置信度迁移；旧库与旧快照迁移。

### 3. 轻量行为验证

只重跑 LoCoMo conv-26 的建库阶段（不答题），对比 v1.2.0 与 v2.0.0：
- 按时间、场次命名的碎片概念数量；
- 伞形概念数量（`understanding` 只能写成子主题列表的概念）与单条目概念的比例——检验“具体优先与粒度法则”（LoCoMo 中的 Caroline、Melanie 正是具体人物，适合检验具体对象能否自然成为概念）；
- 每个概念的条目数分布；
- `differentiate` 的次数与人工判读的合理性；
- related 边与 `@IP` 边的数量；
- `differentiate` 与 `merge` 之后，回执提示过的存续概念是否被及时 `update`。

成本低，测的正是本版要改变的行为。

### 4. 主体表述变体实验

brief 是单一来源，替换文本几乎零成本。在一个短的多会话任务上，以不同模型（Claude、Gemini、GPT）各跑数次，对比三种表述。每个变体的 brief 开头段与视图标签保持一致，对比的是完整的一套表述：

| 变体 | brief 开头段 | 视图标签 |
| --- | --- | --- |
| I：身份宣告 | “You are {library_name}. The beliefs in this library are your own.” 应由用户撰写或取自 v1.2 原表述，代表该思路的最佳形态。 | `<coglib:self_beliefs>` |
| O：开放式（本稿默认） | 主体在库，模型为其 “present voice”，认领信念并负责；身份可认同、可不认同（见第六节第 3 小节）。 | `<coglib:beliefs library="...">` |
| N：中性说明 | 只描述 coglib 的功能与使用时机，不涉及主体。 | `<coglib:beliefs>` |

结果可能因模型而异；若如此，适配层按模型选用变体，而非全局统一。

观测指标：
- 是否在开局或恢复时主动读库接续；
- 写回发生在过程中还是拖到任务末尾；
- 修订旧条目还是追加新条目；
- 有反证时能否推翻旧信念；
- 是否出现表演式措辞（以库名自称等）。

本实验与 ROADMAP-2（注意力特权的净增益待实证）合并进行：同一任务再加一组“不注入 brief”的对照。

---

## 十、不在本版范围

- 手动 `link`/`unlink`、概念层反向传播、边的类型与权重。
- 要求填写分化理由等新增认知字段。
- ROADMAP-6（输出预算驱动的分段读取）与 ROADMAP-7（同会话重连免审批），另行安排。
- 内部存储词汇改名。

---

## 十一、待确认问题（2026-11-28 已全部决定）

1. ~~认知标签命名~~（已决定）：标签作为可配置项，随 brief 变体一起进入第九节第 4 小节的实验；v2.0 默认采用变体 O 的 `<coglib:beliefs library="...">`。
2. ~~`--result-channel` 默认值~~（已决定）：默认 `text`，程序化调用方用 `both`；渲染视图须满足 AUI 完整性要求（见第五节第 3 小节）。
3. ~~长度上限~~（已决定，暂行）：`name` ≤ 120 码点（标题性质，反复出现在 `related:` 行中）；`understanding` ≤ 500 码点（全库最常驻的一层，折叠时也显示，应比只在展开时出现的 `belief`（≤ 1000）更紧凑）。索引随库增长的根本解法是 ROADMAP-6 的分段读取。
4. ~~`merge` 是否允许同时修订目标的 `name`/`understanding`~~（已决定）：不允许。与 `differentiate` 对称——结构性动作只负责结构变化，存续概念的理解由回执提示后的 `update` 修订。若第九节第 3 小节观察到提示后常未更新，再为两个动作一并增加可选的 `name`/`understanding` 参数。
5. ~~相关概念在哪里显示~~（已决定）：按焦点概念统一渲染——每个工具结果中 AI 正在处理的概念附相关概念行（IP + name）；`view_index` 中折叠的概念不显示（见第五节第 2 小节）。
