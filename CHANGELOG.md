# 变更日志

本文件记录已发布版本的重要变更。格式参考 https://keepachangelog.com/zh-CN/1.1.0/ ，版本号遵循 https://semver.org/lang/zh-CN/ 。

## [Unreleased]

### 新增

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

### 变更

- 文档口径：`README.md`、`docs/usage.md`、`docs/architecture.md` 和 `docs/roadmap.md` 现在分开记录 v0.1 当前行为与 P0/P1 目标契约。本次文档变更没有新增引擎功能。附件输入、输入范围证明、版本化报告和 MCP 命令仍须在对应实现合并后另行记录。
- 文档口径：路线图把基点前合成探针改记为历史计划输入，不再把探针结果写成合并后现状。路线图继续保留 P2 和真实模型测量为开放项。
- 验证范围：本次文档变更没有真实模型准确率结果。本次文档变更没有 CA 验证结果。仓库测试仍只证明离线合成路径。
- `.gitignore`：在保留本地私有工具目录忽略规则的基础上，补充环境变量、本地交接与证据目录（`/.bidgate/`）、Python 缓存和构建产物等忽略项。`.env.example` 作为模板继续提交，真实 `.env` 不进 Git。
