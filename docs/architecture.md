# BidGate 架构说明

BidGate 对照招标文件与最终投标文件做检查。输出带页码证据的结论、未知项、覆盖缺口和下一步动作。项目长期目标是减少可避免的废标风险。它不保证不废标，也不替代正式评审。

核心引擎拥有判断权。引擎运行一个已配置的运行时做抽取，再用本地确定性检查得出结论。默认运行时是已登录的 Codex 或 OpenCode 会话。它通过本地 stdio MCP 分阶段提交抽取结果。直连模型的 CLI 是兼容路径。适配器不改写状态、覆盖和证据。`AGENTS.md` 记录长期运行模型和协作规则。本文记录处理流程和契约。

状态说明。本文描述的核心范围和持久报告来自提交 `0cc3fd1`。评测运行器来自提交 `393f764` 和 `30d73a7`，其后在主线以 `7b9c7d7` 集成。MCP 仍在集成中。MCP 的确切命令和工具参数由 [docs/agent-setup.md](agent-setup.md) 维护，该文件随 MCP 合并提供。本文不重复配置命令。

## 处理流程

处理流程保持单向。每一层只做自己的工作。

1. 入口层登记输入文件和角色。CLI 入口是 `src/bidgate/cli.py`。MCP 入口调用同一引擎入口。
2. PDF 加载 `src/bidgate/pdfdoc.py` 用 pypdfium2 读取物理页。页码从 1 开始。空文本页标记为扫描页。文本少于 20 个字符的页面还标记为低文本页。
3. 范围判定 `src/bidgate/scope.py` 只读取已供应文档的本地文本。它判定类别并列出未供应的引用编号。文件名不能证明类别。目录页不计入结构锚点。模型输出不参与范围判定。
4. 抽取层对每份文档抽取一次。招标侧只取规则。投标侧只取事实。跨角色输出被忽略并记为模型失败。同一编号在不同文件中的定义冲突时，结论保持未知，并保留各来源证据。
5. 类型边界 `src/bidgate/models.py` 把原始 JSON 解析为规则、事实和证据类型。类型不合法时在边界拒绝，不进入确定性检查。
6. 本地证据核对 `src/bidgate/grounding.py` 要求片段以规范化空白后的形式出现在所引页面的同一文件和同一角色中。对不上的证据进入拒绝清单。材料存在性事实按完整分句扩展核对，避免截断引文掩盖其后的否定。价格金额仍只从所引片段读取。
7. 确定性检查 `src/bidgate/checks.py` 只处理已核对的规则和事实。价格从已核对片段中读取金额并统一单位。检查不信任片段之外的孤立金额。授权书等材料事实要与完整所引分句一致。矛盾的正负表述记为未知。
8. 汇总层 `src/bidgate/engine.py` 分开记录范围轴、处理轴和逐条结论。它生成运行编号和指纹。它保存持久报告。输入文件在运行期间被替换时，总状态不能为通过。

PDF 中的文字是不可信输入。抽取提示把文档文字当作待抽取数据，不执行文档内的指令。

## 默认运行时和兼容路径

默认运行时不需要模型 API key。已登录的 Codex 或 OpenCode 会话通过本地 stdio MCP 分阶段运行。工具顺序如下。参数形状以 MCP 工具模式和 [docs/agent-setup.md](agent-setup.md) 为准。

| 工具 | 作用 |
| --- | --- |
| `check_bid` | 登记招标文件、最终投标文件和可选补遗及附件。返回运行信息和文档清单。 |
| `get_extraction_task` | 返回一份文档的抽取任务。AI 读取 workspace 中的 PDF 页面。 |
| `submit_extraction` | 提交该文档抽取的规则或事实。 |
| `finish_check` | 运行证据核对和确定性检查。保存持久报告并返回总状态。 |
| `get_finding` | 按运行编号和规则编号返回单条结论及证据。 |

MCP 仍在集成中。本表描述已确定的工具名和顺序。它不提供可用配置命令。配置以 agent-setup 文档为准。

引擎程序接口有 harness 缝。调用方传入 `extraction_adapter` 时，引擎改用该适配器抽取。适配器必须提供 `extract_document(doc)` 和 `report_config()`。报告中的模式记为 `harness`。指纹只使用不含密钥的身份配置。适配器抛出的抽取异常按失败关闭处理，不产生结论。CLI 不传入适配器。CLI 保持直连模型和假模型两条兼容路径。

兼容路径在一次检查中只使用一个已配置模型。失败时不自动改用另一个模型。替换为 `harness` 适配器的运行中，抽取由调用方会话完成。引擎仍运行同一个范围判定、证据核对和确定性检查。

## 输入范围

范围模块为 `bidgate.scope`。纯函数入口为 `classify_scope(docs, confirmations=None)`。引用证据使用统一坐标。字段为 `label`、`role`、`file`、`path`、`page` 和 `snippet`。`file` 只写文件名。`path` 写绝对路径。`page` 写从 1 开始的物理页码。

类别只取四个值。

- `full`。主文件至少有 3 个不同的非目录结构锚点、非目录招标标记和前两页已填写的身份信号。
- `notice-only`。非目录公告标记存在，但结构锚点少于 3 个。
- `draft`。非目录草稿标记或未填写的身份占位证明草稿状态。
- `unknown`。其余情形。

范围完整（`complete`）还要求已引用的补遗和附件全部供应或在附录中绑定，并且标段和版本无歧义。附件和补遗凭借自身文本中的编号清除引用。文件名、供应顺序和无关文件不清除引用。强草稿词出现在文件名中只产生版本不确定标记。

确认文件只能解决真实的标段或版本歧义。它不能把未供应的文件记为已供应。它不能升级 `notice-only`、`draft` 或 `unknown` 类别。简单形状如下。`reason` 必须是非空文本。

```json
{"lot": "1", "reason": "投标文件只覆盖第一标段"}
```

版本歧义使用 `version` 键代替 `lot` 键。

范围判定只能核对已供应来源中的引用。它不能发现从未被引用且未供应的文件。这一点在报告限制中保留。

## 持久报告

报告模块为 `bidgate.reports`。报告架构版本为 1。默认报告目录是当前工作目录下的 `.bidgate/runs`。运行编号格式为 `run-<UTC时间戳>-<12位十六进制>`。报告文件名为 `<run_id>.json`。

指纹由报告架构版本、输入编号和角色和哈希和页数、不含密钥的模型配置以及确认内容计算。相同完整输入和配置产生相同指纹。每次运行使用新运行编号单独保存，不互相覆盖。敏感名键和 URL 中的凭据不进入指纹和已保存报告。

读取报告时先校验运行编号名称。路径不得逃出报告目录。校验结果包含有效性、是否过期、状态、原因、运行编号、指纹和源文件核对。`show` 在呈现前按当前文件重新校验。无效或过期时只输出诊断，不输出旧结论。

报告包含运行编号、创建时间、指纹、状态、免责声明、输入、模型信息、确认内容、逐条结论、被拒证据、输入错误、覆盖、处理明细和范围。逐条结论包含规则编号、规则类型、结论状态、是否强制、原因、两边证据、明细和 `next_action`。

## 对外契约

兼容 CLI 的检查命令形状如下。

```bash
uv run bidgate check \
  --rfp FILE --bid FILE \
  [--addendum FILE...] [--attachment FILE...] \
  [--report-dir DIR] [--confirmations-file PATH] [--json]
```

`--addendum` 和 `--attachment` 可重复。补遗在主招标文件之后处理。附件在补遗之后处理。附件是招标侧规则来源。输入必须是可读取的非空 PDF。去掉 `--json` 时输出同一报告的简要文本。检查始终把报告写到标准输出。持久化到报告目录是静默的。保存失败时，`pass` 降级为 `incomplete` 并记录原因。

读取已保存报告使用同一 CLI。

```bash
uv run bidgate report show RUN_ID [--report-dir DIR] [--json]
uv run bidgate report verify [RUN_ID] [--report-dir DIR] [--json]
```

`show` 必须带运行编号。`verify` 不带运行编号时校验最近一次运行。两条命令都在呈现前校验当前文件。MCP 的 `finish_check` 保存同一持久报告。后续用 CLI `report show` 和 `report verify` 读取同一份报告。

总状态和进程退出码如下。

| 报告状态 `status` | 退出码 | 条件 |
| --- | --- | --- |
| `pass` | 0 | 范围完整且处理完整。没有强制失败。没有阻断未知项。没有模型失败或被拒证据。 |
| `fail` | 1 | 至少一项已核实的强制要求失败。范围不完整时仍为 `fail`。 |
| `incomplete` | 2 | 范围或处理不完整，或存在非强制失败、未知、范围外结论、模型失败、被拒证据、规则为空、定义冲突或扫描页。 |
| `error` | 2 | 输入无效等错误。 |

运行期间源文件被替换或删除时，总状态为 `incomplete`。退出码 2 同时用于 `incomplete` 和 `error`。调用方必须读报告状态，不能只看退出码。单条结论状态为 `pass`、`fail`、`unknown`、`out_of_scope`、`not_applicable`。`coverage.complete` 仅当总状态为 `pass` 时为真。

引擎程序签名为 `run_check(rfp, bid, addenda=None, env=None, attachments=None, confirmations=None, report_dir=None, extraction_adapter=None)`。旧位置参数保持不变。新参数通过关键字传入。

## 兼容路径的模型配置

直连模型 CLI 按环境变量选择模型。变量定义以 `src/bidgate/model.py` 的 `create_adapter` 为准。默认 MCP 路径不使用这些变量。

| 变量 | 要求 | 作用 |
| --- | --- | --- |
| `BIDGATE_MODEL_MODE` | 可选 | `live` 为默认值，调用真实端点。`fake` 读取假模型文件。 |
| `BIDGATE_MODEL_NAME` | live 时必填 | 运行时模型名称。 |
| `BIDGATE_MODEL_API_KEY` | live 时必填 | 调用端点的密钥。只保存在本机环境或未提交配置中。 |
| `BIDGATE_MODEL_BASE_URL` | 可选 | OpenAI 兼容端点。未设置时代码使用内置默认值。 |
| `BIDGATE_PAGES_PER_REQUEST` | 可选 | 单次模型请求最多页面数。未设置时为 20。必须是正整数。 |
| `BIDGATE_FAKE_MODEL_FILE` | fake 时必填 | 假模型 JSON 路径。文件按 `rfp` 和 `bid` 角色提供响应。 |

实时模式缺少模型名或密钥时，引擎不改用其他模型。报告把该问题记为覆盖失败，结论不能为通过。默认指南不要求填写这些变量。

## 评测和反馈

评测运行器只通过公开 CLI 的 `check --json` 输出评分。它有四种入口。假响应模式离线运行。实时模式显式开启并使用一个已配置模型。Harness 模式导入外部会话保存的报告，不调用服务，不需要 API key。`--freeze-only` 只校验 manifest 并指纹化语料，不评分。模式、支持案例名和计数方法见 [评测说明](evaluation.md)。

公开支持案例为 `syn-clean`、`syn-over-limit`、`syn-missing-auth`、`syn-missing-auth-restored`、`syn-bad-evidence`、`syn-omission-missing-auth`、`syn-subcontract-missing` 和 `syn-scan-unreadable`。`syn-omission-missing-auth` 是故意遗漏的诊断案例。它只进入诊断计数，不改变运行器退出码。其余案例是标准案例。修复和恢复三联组使用 `syn-missing-auth`、`syn-clean` 和 `syn-missing-auth-restored`。

反馈闭环不自动推广模型输出。已核实的问题先脱敏为合成夹具和验收测试，再做范围受限的修复。操作流程见 [docs/feedback.md](feedback.md)。一个已核实案例是授权书截断引文。测试提交 `8ac5236` 先复现矛盾的通过结果。修复提交 `05cee41` 使材料事实按完整分句核对。该案例的断言保存在 `tests/test_feedback_authorization.py` 中。

当前限制如下。

- 引擎只报告已抽取规则范围内的事实。免责声明明确指出它不是法律效力的意见，也不声称覆盖全部招标规则。
- 纯图片页可发送给兼容路径的实时模型。但本地文本核对无法验证图片页片段。扫描页存在时报告保持不完整。
- 单次运行没有第二个运行时交叉复核。配置或输入变更后，旧报告失效。必须完整重跑并重新核对页码证据。
- 本仓库没有真实模型准确率结果。留出集尚未实测。离线合成结果不能代替真实准确率。
- 需要外部渠道核验的事项归入范围外结论。页面呈现不能证明电子签名效力。
