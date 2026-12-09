# 变更日志

本文件记录已发布版本的重要变更。格式参考 https://keepachangelog.com/zh-CN/1.1.0/ ，版本号遵循 https://semver.org/lang/zh-CN/ 。

## [Unreleased]

### 新增

- 输入范围判定：本地代码按已供应文档正文判定 `full`、`notice-only`、`draft` 和 `unknown` 类别，并列出未供应的补遗、附件和标段问题。范围不完整时总状态不能为 `pass`。
- 附件输入：`bidgate check` 增加可重复的 `--attachment`。附件在补遗之后处理，并作为招标侧规则来源。
- 持久报告：每次检查生成运行编号和指纹并保存到报告目录。相同输入和配置产生相同指纹。不同运行使用不同运行编号。
- 报告读取命令：`bidgate report show RUN_ID` 读取并校验指定运行的报告。`bidgate report verify [RUN_ID]` 校验指定运行或最近运行。文件改变后只返回过期诊断，不呈现旧结论。
- 确认文件参数：`--confirmations-file` 只解决真实的标段或版本歧义。它不能把未供应的文件记为已供应。
- 引擎 harness 缝：`run_check` 接受调用方传入的 `extraction_adapter`。调用方会话可以不使用 API key 完成抽取。引擎仍运行范围判定、证据核对和确定性检查。
- 默认 MCP 路径：本地 stdio 服务已合入。工具顺序定为 `check_bid`、`get_extraction_task`、`submit_extraction`、`finish_check`、`get_finding`。用户只配置本地 stdio 命令和 workspace。确切配置由 `docs/agent-setup.md` 维护。
- 高风险规则：本地 backstop 从招标文本重新得到窄模式规则。仅显式且范围兼容的补遗替代可以免除材料。扫描图片候选只报告表观字段，有投标侧文本支持或绑定确认时才提升。分块失败、扫描渲染失败和不受支持的图片候选都会阻止通过。
- 图片裁剪命令：`bidgate report crop RUN_ID CANDIDATE_ID --output FILE` 先按当前源哈希复核报告，再导出候选裁剪图。
- 逐条下一步动作：每条结论增加 `next_action`，说明修复或人工复核的下一步。
- 评测运行器：支持假响应、实时单模型和 harness 导入三种评分模式，以及只冻结不评分的 `--freeze-only`。支持案例和计数方法见 `docs/evaluation.md`。
- 已核实反馈回归测试：授权书截断引文案例先复现错误通过，再修复为完整分句核对。

### 变更

- 默认运行方式：从要求用户配置模型端点和 API key 改为使用已登录的 Codex 或 OpenCode 会话。直连模型 CLI 保留为兼容路径。
- 总状态规则：`pass` 现在要求范围完整且处理完整。已核实的强制失败在范围不完整时仍为 `fail`。运行期间源文件改变时总状态为 `incomplete`。
- 报告保存失败：持久化失败时，原 `pass` 降级为 `incomplete` 并记录原因。
- 评测模式标记：假响应指标不再与真实模型指标混算。故意遗漏案例只进入诊断计数，不改变运行器退出码。
- 文档口径：README 和各专题文档按默认 MCP 路径、兼容 CLI、评测运行器和反馈记录分工。本文描述的是未发布变更。真实准确率和留出集结果仍须按各自验收更新。

### 修复

- 授权书材料事实：只引用材料名而漏掉其后否定的截断片段，不再支持“已提供”结论。投标侧的肯定和否定表述同时存在时，结论为未知。
- 文档内附件标题：同一文档中表头之后的锚定编号标题可以绑定引用。行首普通段落不算标题。引用和标题名称不一致时，缺附件仍被报告。

本文件此前的 v0.1 变更如下。

- PDF 检查命令：`bidgate check --rfp <rfp.pdf> --bid <bid.pdf> [--addendum <addendum.pdf> ...] --json`。
- 带页码证据的 JSON 结果：每条有依据的结论带 RFP 与投标文件的页码和原文片段。缺少证据的条目被明确标出并留待人工复核。
- 单模型运行：一次运行只使用一个配置模型，失败时不自动切换模型。每次模型请求最多包含的页面数可调（`BIDGATE_PAGES_PER_REQUEST`，默认 20）。
- 确定性检查：报价与最高限价的比较，以及授权书、分包等所选材料条件检查。
- 不完整情形的防护：未知、出错或证据不足的条目写明原因并留待复核，不输出“通过”。扫描页无法读取时同样留待复核。
- 合成文档回归测试：覆盖正常、超限价、缺授权书、扫描不可读和分包证明缺失等合成场景，测试离线运行且不调用真实模型。
- MIT 许可证（`LICENSE`）和根目录说明文档：`README.md`、`CONTRIBUTING.md`、`SECURITY.md`、`CODE_OF_CONDUCT.md`。
- GitHub 社区模板：Bug 与功能请求 Issue 模板、Pull Request 模板。
- CI 与依赖更新配置：最小权限的测试、lint 与构建流水线，以及 uv 与 GitHub Actions 的 Dependabot 配置。CI 不包含发布密钥，不自动发布到 PyPI。
- 合成测试样本及生成脚本（`tests/fixtures/`）。样本中的实体与金额为虚构内容，不可投标。
- 发布手册 `docs/releasing.md`，包含本地 `uv build`、检查和打标签步骤。
- `.gitignore`：在保留本地私有工具目录忽略规则的基础上，补充环境变量、本地交接与证据目录（`/.bidgate/`）、Python 缓存和构建产物等忽略项。`.env.example` 作为模板继续提交，真实 `.env` 不进 Git。
