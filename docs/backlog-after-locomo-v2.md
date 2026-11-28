# LoCoMo v2 实测后的问题清单（2026-11-28，待决定，尚未实施）

来源：LoCoMo conv-26 的 2×2 实验（coglib v1.0.1 / v2.0.0 × 中性 / 定向建库）。运行目录在
`experiments/runs/20261128-locomo-v2-build/`，其中 `NOTES.md` 记录各轮做法，`metrics/` 存结构指标与各库全文，
`compare_qa.py` 做 QA 对比。知衡中对应的条目为 ROADMAP-9、ROADMAP-10、HARNESS-2、HARNESS-5、COGMEM-5、EMPIRIC-6..9。

## A. 契约在使用点上没有自洽（候选 v2.0.1）

模型几乎每个 session 都读完整手册（15–19 次 / 19 个 session），但仍然出现下列错误。所以问题不在规则有没有送到，
而在模型写调用的那一刻看到的东西。

1. **扁平化 schema 丢了按 action 区分的必填字段。** 为兼容 Claude Code，必填项取各分支的交集，结果 write_entry
   只剩 `action` 和 `entry_ip` 必填。模型把 create 需要的 explanation 当成可选并传了空串（v2 定向 r1 有 8 次）。
   报错只说 “expected exactly one allowed argument combination”。
   候选改法：工具描述按 action 写明必填字段；报错列出缺失字段名；或者按 action 拆分工具（会改动契约结构，要单独讨论）。
2. **字符长度上限模型量不出来。** belief 写到 1033–2105 字符（上限 1000），understanding 写到 514–593（上限 500）。
   报错只说 “string length outside permitted range”。候选改法：报错给出上限和实际长度。
3. **CONCEPT_FULL 要撞上才知道。** 10 条上限没出现在任何工具描述里；view_index 只显示 “(10 entries)”，不标“已满”。
   同一 session 内对同一概念连撞 2–3 次，每条流共 10–21 次。候选改法：view_index 与回执标出已满（如 10/10），
   write_entry 描述写明上限。
4. **IP 格式报错不说规则。** 模型会用带下划线的 IP（如 CAROLINE_ADVOCACY）。报错只说 “does not match required
   pattern”。候选改法：报错写明“只能用大写字母，不能有下划线或数字”。
5. **每个 session 都读一遍完整手册。** 不加 brief 的消融流同样读 18–19 次。initialize_instructions 在 Codex 里
   根本没有送达（见 `aui-as-delivered-v2.0.0.md`），所以这是模型面对陌生工具集、看到 coglib_guide 的描述后自己的选择。
   这是 token 成本。
6. **宿主会丢掉的渠道里放了硬规则。** Codex 不送达 initialize_instructions，还剥掉 JSON Schema 约束
   （maxLength、pattern 等）；Claude Code 送达 initialize_instructions 也时有时无。硬规则必须放进所有宿主都送达的位置：
   描述散文、渲染返回、报错。

## B. 概念图谱只在容量压力下生长

7. **分化只由容量触发。** 11 次分化（含失败重试）都发生在源概念撞上 CONCEPT_FULL 之后，从没有因为理解成熟而主动分化。
8. **分化回执的提示很少被执行。** 回执里 “Consider revising X's understanding” 的提示很少有人照做。
9. **关系边只来自分化。** 直接 create 出来的子主题（MELFAM、CARPETS）和母概念之间没有边，这是“不开放手动连边”的实测代价。
   候选改法：create 时可以声明“从哪个概念长出来”。要先做对照实验。
10. **understanding 被塞进带日期的具体事实。** 整体理解和信条的分层不清。

## C. 元认知与方向

11. **定向建库的效应未复现（已更正）。** 第二轮单库看到的定向增益（67.8% 对 56.3%）在第三轮没有复现：
    同为 v2 + brief 中性配置的两个库就相差 9 pp（56.3% 对 65.3%）。v2 定向三库均值 66.3%（64–68），中性三库 63.7%（56–69），
    定向也许只是让建库更稳。brief 对分数也没有可见收益（加 64.2%，不加 66.6%）。能复现的只有 v2 优于 v1：
    6 个 v2 库均值 65.0%，2 个 v1 库 59.3%，多跳 48.4% 对 34.4%。教训：比较建库方式时，比较单位是库，每种配置至少 3 个库
    （知衡 EMPIRIC-10）。
12. **元认知与契约卡放在哪里（用户主张放进系统提示）。** 候选做法：适配层从 contract.json 生成“元认知 + 精简契约卡”，
    写入宿主规则文件，仅在绑定后生效。写全局还是项目级规则文件待定。用脚手架以 developer_instructions 变体检验各层的作用。

## D. 记忆层

13. **单跳原话细节丢失。** 对 full_context 的差距几乎全在单跳：full_context 独对 19 题，v2 定向独对 0 题。多跳上
    反过来，v2 定向独对 10 题，full_context 独对 3 题。这是 COGMEM-3 设想的可选情景日志层要补的部分。
14. **v1 中性重跑退化成单条流水账。** 模型每轮都 update 同一条条目，直到 explanation 超过 6000 字符，之后写入全部失败。
    v2 是否也会这样，尚无数据。
