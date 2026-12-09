# BidGate 评测说明

本文说明 `tests/evals/` 评测运行器。假响应模式和实时模式只通过公开 CLI 子进程调用引擎：

```bash
bidgate check --rfp FILE --bid FILE [--addendum FILE...] --json
```

运行器不导入引擎内部模块做判断。它读取 JSON 报告，再按 manifest 中的预期逐条评分。引擎契约见[架构说明](architecture.md)。最终投标检查流程见[使用说明](usage.md)。

评测有三种运行模式。假响应模式离线运行，不访问模型服务。实时模式显式开启，只用一个已配置模型。Harness 模式读取外部会话保存的报告，不调用服务，不需要 API key。三种模式的指标分开标记。不把假响应结果写成真实模型结果。`--freeze-only` 不是运行模式。它只校验 manifest 并指纹化语料文件。

## 运行前核对

在仓库根目录运行。先确认检出同时包含引擎包、测试模块和 `tests/evals/`。

```bash
uv run --locked pytest -q
```

预期结果是测试通过。用例数以当次输出为准。不要预写固定计数。收集到 0 项时记录为未验证。缺少测试模块时同样记录为未验证。不要用夹具存在代替运行结果。

## 离线假响应运行

假响应模式是默认值。它设置 `BIDGATE_MODEL_MODE=fake` 并指向假模型文件。假文件路径来自 manifest。运行不需要模型名和密钥。

先跑一个干净案例并重复两次：

```bash
uv run --locked python3 -m tests.evals.eval_runner \
    --manifest tests/evals/manifest.public.json \
    --case-id syn-clean --repeat 2
```

预期可见结果是每个运行一行摘要，末行输出含 `"mode_kind": "fake-offline"` 的 JSON。退出码为 0。同一命令也可以直接运行脚本：

```bash
uv run --locked python3 tests/evals/eval_runner.py \
    --manifest tests/evals/manifest.public.json \
    --case-id syn-clean --repeat 2
```

再跑公开合成全集，并把结果写到检出外：

```bash
uv run --locked python3 -m tests.evals.eval_runner \
    --manifest tests/evals/manifest.public.json \
    --out /tmp/bidgate-eval-results.json
```

当前基点实测的全集退出码为 0。`syn-omission-missing-auth` 故意从假响应中删除授权规则。本地确定性 backstop 从招标文本重新得到该规则，案例按预期判为失败。它仍只记入诊断计数 `diagnostic_totals`，不进入可执行门禁。`syn-bad-evidence` 与 `syn-scan-unreadable` 是负对照案例。招标侧引文是必需锚点。投标侧尝试证据必须记为被拒证据，页码和原因要对上。两例干净，其余强制案例也干净。修复-恢复三联组为通过。改动引擎后重新运行本命令，并按新结果更新本段。

直接运行脚本与 `python3 -m` 形式等价。运行器退出码只看可执行案例。故意遗漏案例单独记在 `diagnostic_totals`。它不改变退出码。退出码定义如下：

| 退出码 | 含义 |
| --- | --- |
| 0 | 所选可执行案例全部按预期评分 |
| 1 | 可执行案例出现评分不一致 |
| 2 | 运行器错误或运行错误，如 manifest 无效、实时凭据缺失、CLI 没有输出 JSON、保存的 harness 报告过期或标签不符 |

`--repeat N` 对每例运行 N 次。每次运行单独保存。不只保留通过的一次。`--out` 写完整结果 JSON。私有运行的结果只写到检出外受控目录。

## 实时单模型运行

实时模式必须显式写 `--mode live`：

```bash
uv run --locked python3 -m tests.evals.eval_runner \
    --manifest tests/evals/manifest.public.json \
    --mode live --case-id syn-clean --out /tmp/bidgate-live-results.json
```

运行前，本机环境必须已有引擎要求的模型变量。变量名和取值方式见[架构说明](architecture.md)的模型配置表。已配置的单模型由引擎直接使用。运行器不换模型。不做双模型投票。缺少模型名或密钥时，运行器在启动任何子进程前以退出码 2 停止。它报错并列出缺失的变量名。密钥值不进入命令行参数。不进入结果文件。

实时运行逐次记录报告中的 `model.mode` 与 `model.model`。结果中的 `mode_kind` 为 `live-single-model`。假响应模式的 `mode_kind` 为 `fake-offline`，`metric_scope` 明确写明它不是真实模型分数。只按实验室价格表才能算费用。本运行器不在没有价格表时估算费用。它只记录每次运行的耗时秒数。

本文在 PR2 任务中没有运行实时模式。实时模式仅由 harness 测试验证凭据缺失时不调用服务。真实端点的兼容性和指标以操作者本地运行记录为准。

## Harness 模式

Harness 模式是主要工作流。它不需要 API key。外部会话，通常是 Codex 或 OpenCode，先对每个案例运行 BidGate 检查。会话把报告保存下来。运行器再离线评分这些保存文件。运行器在 harness 模式下不启动子进程，不访问服务。

报告文件按案例和重复序号存放。`run_index` 从 0 开始。目录布局如下：

```text
<REPORTS_DIR>/<case_id>/run-0.json
<REPORTS_DIR>/<case_id>/run-1.json
```

`<REPORTS_DIR>` 替换为检出外的保存目录。`<case_id>` 替换为 manifest 中的案例编号。重复两次就要保存 `run-0.json` 和 `run-1.json` 两个文件。不要只保留通过的一次。

每个保存文件必须在顶层带以下标签。它可以是报告本身加标签。也可以是外层标签加 `report` 字段，`report` 里放完整报告。两种形状都接受，不要改动报告里的 `status`、`findings` 和证据。标签字段如下：

| 字段 | 含义 |
| --- | --- |
| `mode` | 固定为 `harness` |
| `case_id` | 与文件路径对应的案例编号 |
| `run_index` | 与文件名对应的序号，从 0 开始 |
| `source_sha256.rfp` | 本次检查所用招标文件的 sha256 |
| `source_sha256.bid` | 本次检查所用投标文件的 sha256 |
| `source_sha256.addenda` | 补充文件 sha256 数组。无补充文件时写空数组 |

源文件哈希从冻结结果取。先跑本节后面的只冻结命令，并用 `--out` 写出结果。结果里每个案例的 `files.rfp.sha256` 和 `files.bid.sha256` 就是标签值。也可以在本地对源文件运行 `sha256sum` 得到同一值。

运行器逐个核对标签。标签缺失、`mode` 不是 `harness`、案例编号或序号不一致，都拒绝该文件。源文件哈希与冻结语料不一致时，该文件是过期报告，整份拒绝并记一次运行错误。可执行案例有一份被拒报告时，退出码为 2。通过核对的报告走与假响应模式完全相同的评分。

给外部会话的自然提示词如下。尖括号占位符在发送前替换为实际路径、案例编号和序号。哈希由会话在本地对源文件计算，或从只冻结结果里抄对应案例的值。

```text
请用 BidGate 检查招标文件 <RFP_FILE> 和投标文件 <BID_FILE>，生成 JSON 报告。
把完整报告保存到 <REPORTS_DIR>/<case_id>/run-<run_index>.json。
不要改动报告里的 status、findings 和证据。
在报告顶层补上标签：mode 为 harness，case_id 为 <case_id>，run_index 为 <run_index>，source_sha256 里写刚检查的文件哈希。无补充文件时 addenda 写空数组。
```

在仓库根目录运行。先为一个案例保存两份报告，再评分：

```bash
uv run --locked python3 -m tests.evals.eval_runner \
    --manifest tests/evals/manifest.public.json \
    --mode harness --reports-dir /tmp/bidgate-reports \
    --case-id syn-clean --repeat 2 --out /tmp/bidgate-harness-results.json
```

预期可见结果是每个运行一行摘要，末行输出含 `"mode_kind": "harness"` 的 JSON。退出码为 0。结果文件记录 `reports_dir` 和每份报告的 `report_file` 路径。私有运行的结果只写到检出外受控目录。

## Manifest 格式

公开合成 manifest 是 [tests/evals/manifest.public.json](../tests/evals/manifest.public.json)。私有模板是 [tests/evals/private-label-template.json](../tests/evals/private-label-template.json)。两者形状相同。私有填好的文件只保存在检出外。

顶层字段如下：

| 字段 | 含义 |
| --- | --- |
| `schema` | 固定为 1 |
| `manifest_id` | 本次语料编号 |
| `corpus` | `public-synthetic` 或 `external-private` |
| `cases` | 案例数组，至少一个 |

每个案例的字段如下：

| 字段 | 含义 |
| --- | --- |
| `case_id` | 案例编号，案例内唯一 |
| `project_id` | 项目编号。同一项目各版本共用编号 |
| `project_version` | 版本标签 |
| `split` | `dev` 或 `holdout`。同一项目只能取一个值 |
| `case_kind` | `standard` 或 `deliberate-omission` |
| `documents` | `rfp`、`bid` 和可选的 `addenda` 数组 |
| `fake_model` | 假响应文件相对路径。假响应模式用 |
| `fake_mutation` | 在基础假响应上删规则或删事实。故意遗漏案例用 |
| `expected_status` | 预期总状态 |
| `expected_findings` | 预期逐条结论数组 |
| `repair_triplet` | 三联组编号与角色，无则为 null |

每个文档项都写相对路径、物理页数、`media`、`doc_type` 和 `sha256`。`media` 取值是 `text`、`scan-image` 或 `mixed`。混合文件用 `media_detail` 写明哪一页是扫描页。路径只写相对语料根目录的相对路径。绝对路径和 `..` 路径不合法。公开案例以仓库根为语料根。私有案例以 `--corpus-root` 指定的检出外目录为语料根。

每条预期结论的字段如下：

| 字段 | 含义 |
| --- | --- |
| `semantic_key` | 跨模型编号稳定的语义键，案例内唯一 |
| `rule_id` | 已知时填写的引擎规则编号。未知时为 null |
| `kind` | 规则类型。未知时可为 null |
| `expected_status` | 预期条目状态 |
| `mandatory` | 是否强制 |
| `fatal` | 是否为已知致命项。致命项要精确对齐状态、原因和页面 |
| `expected_reasons` | 预期引擎原因码数组 |
| `expected_pages` | 招标侧与投标侧的预期物理页 |
| `expected_evidence` | 每侧的页码与原文引文 |

每条预期证据还可以写来源与处置字段。`file` 写源文件相对名时，报告证据的来源文件必须对上。`expected_disposition` 默认是 `accepted`。只有负对照案例写 `rejected`。负对照的引文必须被拒，并写明 `expected_rejected_reason`。已知被拒条目编号时还写 `expected_rejected_owner_id`。不要给正常案例写 `rejected` 来掩盖真实的坏引用。

实时模型会给规则编号取新名字。评分按三步匹配。先按显式 `rule_id` 精确匹配。再按 `semantic_key` 匹配。未命中时按 `kind` 加已成立的预期引文匹配。此时引文必须在正确一侧的正确物理页，由同一条证据携带。只按 `kind` 加页码不再匹配。同类型同物理页的无关条款记为规则缺失。每条结果都记录实际使用的 `match_method`。显式编号存在时，备用匹配只作诊断。致命项的精确门禁仍要求编号完全对上。

## 冻结与切分

运行器每次运行都会核对 manifest。任一文档文件缺失或声明的 `sha256` 与文件实际哈希不一致时，运行停止并报出具体案例。未声明哈希的文档计入 `unfrozen_documents`，但不中断运行。填哈希后重新运行，语料即冻结。

结果文件记录两个哈希。`manifest_sha256` 是 manifest 文档本身的规范哈希。`corpus_hash` 覆盖案例编号、文档相对路径和实际文件哈希以及假响应输入。源码文件改一个字节，`corpus_hash` 就变。比较两次运行前，先比这两个哈希。哈希不同则两次结果不在同一语料上。

切分按项目，不按案例。校验器拒绝同一 `project_id` 取两个不同 `split` 的 manifest。`--split dev` 或 `--split holdout` 只选对应切分的案例。公开合成案例同属一个项目编号，全部是 `dev`。留出集用于私有语料。留出集在运行前冻结。用留出集失败定位问题后，该集合转为开发资料。另建新留出集。

外部私有 manifest 先用只冻结命令校验。它只查字段结构和实际文件，不调用服务，不运行引擎。结构错误、文件缺失、声明哈希不符、声明页数与物理页数不符时，退出码为 2 并列出具体案例。在仓库根目录运行公开案例：

```bash
uv run --locked python3 -m tests.evals.eval_runner \
    --manifest tests/evals/manifest.public.json \
    --freeze-only --out /tmp/bidgate-freeze.json
```

预期可见结果是末行输出含 `"mode_kind": "freeze-only"` 的 JSON，退出码为 0。结果文件含 `manifest_sha256`、`corpus_hash`、每个案例的实际文件哈希和已核对的文档数。私有语料把 `<CORPUS_ROOT>` 换成检出外语料根目录：

```bash
uv run --locked python3 -m tests.evals.eval_runner \
    --manifest <CORPUS_ROOT>/manifest.private.json \
    --corpus-root <CORPUS_ROOT> --freeze-only --out <CORPUS_ROOT>/freeze.json
```

## 评分分类

运行器逐条评分，再汇总计数。计数可以重叠。逐项看计数，不要只看总通过率。

| 计数 | 含义 |
| --- | --- |
| `rules_missed` | 预期结论没有匹配到任何报告条目 |
| `false_clearance` | 逐条计数。预期失败却得到通过。包括条目本身通过，也包括整单通过而条目缺失 |
| `false_block` | 逐条计数。预期通过、不适用或范围外却得到失败 |
| `overall_false_clearance` | 整单计数，每次运行最多 1。案例预期总状态为失败，报告总状态却是通过 |
| `overall_false_block` | 整单计数，每次运行最多 1。案例预期总状态为通过，报告总状态却是失败 |
| `unknown` | 预期是确定结论却得到未知或范围外。预期失败却得到不适用也计入。它是未检出，不是错误通过。预期失败而条目缺失且报告不通过时也计入 |
| `bad_citations` | 没有同一条证据同时满足正确一侧、正确来源、正确物理页和完整引文。详见下段 |
| `fatal_exact_mismatches` | 致命预期没有在编号、状态、原因、页码和引文支持上全部精确对齐。缺失的致命条目也计入 |
| `status_mismatches` | 条目状态不一致 |
| `reason_mismatches` | 条目原因集合不一致 |
| `run_errors` | 没有可用报告的运行，包括被拒的过期 harness 报告 |

整单计数与逐条计数分开看。整单错误通过只看两个总状态。逐条错误通过按条目数累计。两者可以同时为零以外的不同值，不要相加。

未知项保留在分母中。未知不是检出。未知也不是错误通过。预期阻断返回未知时记入未检出。预期通过返回失败时记入错误阻断。预期范围外且实际也是范围外是对齐，不计未知。预期失败而实际不适用是错误豁免，记未知，不记逐条错误通过。

引文支持在运行器内只做本地核对。核对同一条证据的来源一侧、来源文件和物理页。核对规范化空白后的完整预期引文是否在非空片段内。缩写的片段不能支持完整引文。引文在错误页而正确页上只有无关文字时，仍记坏引用。负对照条目标为 `rejected` 时，招标侧锚点照常核对。投标侧改为核对被拒证据清单中同来源、同物理页的记录，命名的理由和条目编号必须对上。没有这类被拒记录时，对应物理页的扫描诊断也可以满足。它不做第二个模型裁判。语义支持需要人工标注裁定。

## 重复运行与修复恢复三联组

修复-恢复验证只改一个主要问题。三条腿必须同属一个三联组：

1. `broken` 腿是问题版本。致命条目要按预期原因和页码检出。
2. `repaired` 腿是修复版本。同一语义键不再是失败。没有新增错误阻断。
3. `restored` 腿恢复问题版本。致命条目再次按预期检出。

三条腿都成立，三联组才通过。运行器只在选齐三条腿时评三联组。少选一腿时跳过该组，不误判失败。`--repeat` 的每一轮都单独评一次三联组。

公开案例 `synthetic-missing-auth-1` 是现成三联组。`syn-missing-auth` 是问题腿。`syn-clean` 是修复腿。`syn-missing-auth-restored` 是恢复腿。先跑问题版本，再换修复版本，再恢复。这条顺序证明测试定位到了授权书缺失这一项。

## TypeCraft 配对合成

私有投标默认用合成配对生成。单一 Markdown 源文同时生成 DOCX 和最终测试 PDF。DOCX 由 TypeCraft 生成。PDF 由 ReportLab 按同一源文生成。两者内容同源，只差格式。

先备好工具和字体。TypeCraft 的来源按优先级取一处。显式 `--typecraft` 路径最高，其次是 `BIDGATE_TYPECRAFT_DIR`，都没有时才查找仓库根下 `tools/TypeCraft`。已配置的路径无效时直接报错，不回退到其他副本。PDF 生成需要 `fixtures` 依赖组中的 reportlab 和 pillow。还需要中文字体。字体按 `BIDGATE_CJK_FONT`、用户字体目录和系统 Noto 路径查找。与现有夹具生成脚本同一规则。

在仓库根目录运行，输出目录写到检出外：

```bash
uv run --with reportlab --with pillow python3 -m tests.evals.typecraft_synth \
    --source tests/fixtures/source/bid_clean.md \
    --out-dir /tmp/bidgate-synth \
    --typecraft /path/to/TypeCraft
```

预期结果是输出目录出现同名的 `.docx` 与 `.pdf`。命令行输出一段 JSON，含两个文件路径和 PDF 页数。不要把输出写进已跟踪夹具目录后直接提交。先审查差异。

TypeCraft 缺失时，合成工具以退出码 2 报错并写明查找路径。只生成 PDF 时加 `--skip-typecraft`：

```bash
uv run --locked python3 -m tests.evals.typecraft_synth \
    --source tests/fixtures/source/bid_clean.md \
    --out-dir /tmp/bidgate-synth --skip-typecraft
```

离线测试在本检出没有 TypeCraft 时跳过 DOCX 腿。PDF 腿仍可由 reportlab 测试覆盖。DOCX 不是稳定 CLI 的承诺输入。它只用于本地合成配对。

## 私有案例标注

真实招标文件只在本地受控目录读取和标注。仓库内只留模板。把模板复制到检出外，填本地编号和相对路径。相对路径以语料根为准。文档项填物理页数、媒体类型和文档类型。`<CORPUS_ROOT>` 是操作者本机检出外目录的占位符，运行前替换为实际目录。

标注时逐项填写预期结论。`semantic_key` 用本地稳定键。`rule_id` 不知道时写 null。`expected_pages` 写物理页。`expected_evidence` 的 `quote` 写原件物理页上的原文。已知致命项标 `fatal: true`。预期原因写引擎原因码。原因为空时写空数组。

合成投标用上一节的配对合成生成，并把生成的相对路径写进 manifest。真实投标如需使用，只留在检出外。manifest 仍只写相对路径和哈希。不要把真实文件名、真实引文和真实报告提交到 Git。

私有实时运行示例中，`<CORPUS_ROOT>` 先替换为实际目录：

```bash
uv run --locked python3 -m tests.evals.eval_runner \
    --manifest <CORPUS_ROOT>/manifest.private.json \
    --corpus-root <CORPUS_ROOT> --mode live --repeat 2 \
    --out <CORPUS_ROOT>/results.json
```

私有 manifest 的冻结哈希由运行器核对。未填哈希的文档计入 `unfrozen_documents`。标注冻结后，新增修正用新编号。不要改已冻结的标签后继续沿用旧结果比较。

私有标注先跑只冻结命令。命令通过后，语料根和每个文件的实际哈希已经固定。Harness 会话保存报告时抄这些哈希作标签。本地私有语料的规模以检出外清单为准。本文不写本地文件数。操作者报告的本地计数没有在本检出核对，不写成已验证事实。

扫描页或伪造片段的负对照不要写成期望成立的投标证据。这类条目写 `expected_disposition: rejected`，并写明被拒理由。招标侧引文仍是必需锚点，要在正确物理页成立。

## PR1 尾随报告字段

后续引擎可以在报告中追加字段。评分器只读顶层 `status` 与 `findings`。它忽略多余顶层字段、条目多余字段和覆盖多余字段。可选字段缺失时按空处理。没有 `status` 或 `findings` 的报告记一次运行错误，不让整个批次崩溃。因此故意遗漏在当前引擎上记逐条和整单错误通过。它只进入诊断计数。在声明不完整的后续引擎上，同一遗漏记规则缺失和未知，不记错误通过。引擎集成阶段若安全检出该遗漏，再更新对应测试期望。

## 已跟踪合成夹具

公开案例全部使用已跟踪合成夹具。文件都在 `tests/fixtures/` 下。

| 文件 | 内容 |
| --- | --- |
| `tests/fixtures/rfp.pdf` | 合成招标文件，共 5 页。第 2 页写最高限价。第 3 页写分包条件。第 4 页写授权书要求。第 5 页写开标一览表和签章核验说明。 |
| `tests/fixtures/bid_clean.pdf` | 合成投标文件，共 4 页。价格、授权书和不拟分包声明均齐全。 |
| `tests/fixtures/bid_over_limit.pdf` | 合成投标文件，共 4 页。投标总价超过限价。 |
| `tests/fixtures/bid_missing_auth.pdf` | 合成投标文件，共 4 页。第 3 页写明未提供授权书，且不属于法定代表人参加。 |
| `tests/fixtures/bid_subcontract_missing.pdf` | 合成投标文件，共 4 页。第 4 页声明拟分包，但未提供分包主体资质证明。 |
| `tests/fixtures/bid_scan_unreadable.pdf` | 合成投标文件，共 4 页。第 3 页是纯图片页，没有文本层。 |
| `tests/fixtures/source/bid_clean.md` | Word 样本和 clean 投标文件共用的合成源文，也是配对合成的源文示例。 |
| [夹具元数据](../tests/fixtures/metadata.json) | 记录限价、规则页码、场景页码和生成路线。 |

所有夹具都标注合成测试样本，不可投标。实体、人员和金额都是虚构的。不要把真实采购文件复制到本目录。

## 限制

假响应指标只证明运行器、评分器和确定性引擎行为。它不证明真实模型的抽取能力。真实模型指标必须用 `--mode live` 在本地另跑，并按报告中的模型名分开记录。

本地文本核对不能验证纯图片页的引文。扫描页条目保持未知。需要外部核验的事项保持范围外。单模型没有交叉复核。模型或配置变更后，旧结果失效。出现新结论时完整重跑并按新哈希比较。

本运行器不计算费用。它只记录耗时。没有可靠价格表时不估算费用。评测记录保存在检出外。记录中写提交版本、manifest 哈希、语料哈希、切分、重复次数和退出码。

Harness 模式只核对保存文件自带的源文件哈希标签。它不能证明会话当时真的运行了该报告对应的引擎。标签对上只证明文件没有过期到另一份源文件上。会话记录本身留在检出外。
