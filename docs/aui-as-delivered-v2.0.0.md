# coglib v2.0.0 的 AUI：设计了什么，模型实际看到了什么（2026-11-28）

本文说明在 LoCoMo 实验中，Codex 0.172.0（gpt-6-luna）里的模型拿到 coglib MCP 后实际看到的内容。所有结论都来自实物抓取，
原始材料存放在 `experiments/runs/20261128-locomo-v2-build/aui-capture/`：

- `wire.jsonl`：服务端真实下发的 initialize 结果和 tools/list。
- `probe*.txt`、`probe2.jsonl`：探针问题与模型的自述。
- `replay-s014.txt`：一个真实建库 session 的逐条回放。

## 1. 我们设计的 AUI 有七个渠道

| 渠道 | 内容 | 体量 |
|---|---|---|
| initialize_instructions | 库是什么；绑定后调用 view_index；“Call coglib_guide for the full rules”（脚手架额外在前面加了 “pre-bound” 说明） | 441 字符 |
| 工具名 + 工具描述 | 8 个工具（脚手架隐藏了绑定和改名类工具），描述以元认知散文为主 | 描述合计约 4.7k 字符 |
| 字段描述 + JSON Schema 约束 | maxLength（1000/6000/4000/500/120）、pattern（IP 只能用大写字母）、enum、required | tools 的 JSON 共 12.1k 字符 |
| coglib_guide 工具 | 完整手册：主体、更新时机、三层结构、概念演化、@IP 复核等；“每个概念最多 10 条”只出现在这里第 5 节 | 7.2k 字符 |
| 工具返回（渲染视图） | `<coglib:beliefs>` 视图、回执、`related:` 行、`hint:` 行、`<coglib:review_alert>` | 按需 |
| 报错 | `[error CODE] message` 加 field/reason 明细 | 按需 |
| 宿主适配层注入（developer 指令） | 规则锚点 + brief | 约 1.9k 字符 |

## 2. Codex 实际交给模型的内容

用探针会话核实（`probe*.txt`；会话不调用任何记忆工具，只让模型如实报告看到了什么）：

1. **会话开始时**，模型只知道“有一个延迟加载的 `mcp__memory` 命名空间”。工具名、工具定义、initialize_instructions 都看不到。
2. **initialize_instructions 从头到尾没有送达。** 即使把工具定义加载进来，模型也报告 “NOT SHOWN”。
   脚手架加的 “This session is pre-bound…”，以及 “Call coglib_guide for the full rules”，模型一句都没看到。
   （Claude Code 里则时有时无：主会话开始时没有，同一会话压缩后又出现了，见知衡 HARNESS-3。）
3. **工具定义要靠模型自己发现。** 模型通过 code mode 的 `functions.exec` 检索 `ALL_TOOLS` 元数据。拿到的声明是
   TypeScript 风格的签名：参数名、类型、enum、是否必填，以及描述散文。
4. **JSON Schema 的约束全部被剥掉。** maxLength、minLength、pattern、maxItems 都 “NOT SHOWN”。字符上限只剩字段描述里那句
   “up to 1000 characters”；IP 规则只剩描述里的 “in uppercase letters”。
5. **必填项只有 `action` 和 `entry_ip`。** 这是我们为 Claude Code 做的扁平化造成的。其余字段都显示为可选，
   create 需要的四个字段只剩工具描述里那句 “give all four fields”，而且没说是哪四个。
6. **“每个概念最多 10 条”在工具层的任何地方都看不到。** 模型只在 manage_concept 描述里看到一句含糊的
   “preflight … capacity”。
7. **developer 指令能送达。** 脚手架通过 `developer_instructions` 注入的锚点和 brief 确实到了（另有 PLUM 探针验证）。

所以对 Codex 里的模型而言，真正在场的只有六样：工具名与描述散文（要自己去发现）、参数名/类型/enum/扁平化的必填项、
渲染后的工具返回、报错文本、它自己选择去读的 coglib_guide，以及适配层注入的 developer 指令。

对比 Claude Code：Claude 看到的工具定义保留了完整的 JSON Schema（含 maxLength 和 pattern），但 initialize_instructions
时有时无，工具也是延迟加载的，而且 /mcp 重连后可能是旧 schema（HARNESS-3）。不同宿主丢掉的东西不一样。

## 3. 模型的实际经历：一个 session 的回放（v2 定向 r1，s014）

1. `view_index` 返回 7 个展开的概念，其中 MELANIE、FRIENDS、CAROLINE 都显示 “(10 entries)”，但没有任何提示说 10 就是上限。
2. 调用 2–15：7 条 `write_entry create`，都漏了 explanation，每条重试一次，连续 14 次 `[error INVALID_ARGUMENT] …
   expected exactly one allowed argument combination`。报错不说缺了哪个字段。
3. 调用 16：模型去读 coglib_guide。调用 17：补了一个空字符串 explanation，又被拒。
4. 调用 18 起：补全字段后，FRIENDS-12、MELANIE-11、CAROLINE-11、FRIENDS-13 都撞上 CONCEPT_FULL。只有写进
   LGBTQART 的 3 条成功了。
5. 25 次预算用掉 24 次，7 条事实只存进 3 条。模型最后却报告 “Recorded Session 14's key updates…”，把失败的那几条也算了进去。

## 4. 结论：AUI 前端失败在哪里

- **设计依赖了宿主会丢掉的渠道。** initialize_instructions（Codex 不送达，Claude Code 时有时无）、JSON Schema 约束（Codex 剥掉）、
  按 action 区分的必填项（被我们自己的扁平化丢掉），都在其中。硬规则恰恰放在这些渠道里。
- **在场的渠道没有承担起硬规则。** 工具描述以元认知散文为主，硬规则只零散地写在里面；10 条上限只在手册里；
  报错只说“不符合”，不说怎么改；回执和视图不显示容量。
- **模型因此只能靠撞错来学规则，而且错误信息无法让它收敛。** 这不是模型不守规则，而是规则没有出现在它写调用的那一刻。

改进方向（待决定）：
- 每一条硬规则都要放进所有宿主都会送达的位置：工具描述或字段描述的散文、渲染返回（例如容量 “10/10”）、
  可直接照着改的报错（上限与实际长度、缺失字段名、IP 规则）。
- 不能依赖 schema 约束和 initialize_instructions。
- 元认知和精简契约卡走适配层注入或规则文件。见 `backlog-after-locomo-v2.md`，以及知衡 ROADMAP-9、ROADMAP-10。
