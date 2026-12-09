# BidGate

BidGate 对照招标文件 PDF 与最终投标文件 PDF 做检查。引擎输出带页码证据的结论、未知项和覆盖缺口。没有证据的条目列为需要人工复核。BidGate 不输出无证据的“通过”。它供投标准备阶段自查使用，不替代正式评审，也不保证不废标。

## 默认运行方式

默认方式使用你已经登录的 Codex 或 OpenCode。它通过本地 stdio MCP 调用 BidGate。MCP 工具按固定顺序分阶段运行。AI 读取当前 workspace 中的 PDF 并提交抽取结果。本地引擎做证据核对和确定性检查，再给出结论。

你只需要配置两项。第一项是本地 stdio 命令。第二项是 workspace。默认方式不需要模型 API key。你不需要在 BidGate 内再登录任何账号。确切命令和客户端配置见 [docs/agent-setup.md](docs/agent-setup.md)。

MCP 工具顺序如下。

1. `check_bid` 接收招标文件、最终投标文件和可选补遗及附件路径。工具创建一个任务并返回 `job_id` 和文档清单。
2. `get_extraction_task` 返回一份待抽取文档的任务。AI 按任务阅读 workspace 中的 PDF 页面。
3. `submit_extraction` 提交该任务的规则或事实抽取结果。
4. `finish_check` 运行本地证据核对和确定性检查。工具保存持久报告并返回总状态和 `run_id`。
5. `get_finding` 按运行编号和规则编号返回单条结论及两边证据。

适配器只能调用工具和呈现结果。它不能改写状态、覆盖范围和证据。引擎拥有判断权。MCP 服务已在本检出中合入。仓库测试通过真实 stdio 子进程跑过完整工具循环。单独的已登录 Codex 会话完整循环尚未在本文验证。状态见 [docs/roadmap.md](docs/roadmap.md)。

直连模型的 CLI 是兼容路径，不是默认路径。兼容路径的命令和环境变量见 [docs/usage.md](docs/usage.md) 和 [docs/architecture.md](docs/architecture.md)。默认指南不要求你获取 API key。

## 边界

- 输入以 PDF 为准。一次检查传一份招标文件 PDF、一份最终投标文件 PDF。可选补遗 PDF 可以重复传入。招标文件引用的附件 PDF 可以用附件参数传入。
- 输入范围由本地代码按已供应文档正文判定。文件名不能证明类别。范围不完整时，总状态不能为 `pass`。已核实的强制失败仍可使总状态为 `fail`。
- 每次检查都保存一份持久报告。报告带运行编号和指纹。文件内容改变一字节后，旧报告校验失败并标记过期。不要把旧报告当作当前结论。
- PDF 页面内容被发送给谁，取决于运行方式。默认方式由你登录的 Codex 或 OpenCode 会话处理页面。兼容路径把页面发送到你配置的模型端点。运行前确认端点可信，并确认你有权发送这些文件。
- 扫描页或图片页读不出内容时，相关条目保持未知并列为需要人工复核。发送图片不等于证据成立。
- 页面只能证明文件写了什么。本仓库没有 CA 签章验证结果。仓库测试使用合成样本和假响应，可离线运行。仓库没有真实模型准确率结果。留出集尚未实测。

## 快速开始

要求：Python 3.12 或更高版本，[uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/wskeei/BidGate.git
cd BidGate
uv sync
```

先按 [docs/agent-setup.md](docs/agent-setup.md) 配置本地 stdio MCP 命令和 workspace。然后在 Codex 或 OpenCode 中给出招标文件路径、最终投标文件路径和全部补遗路径。AI 调用上述五个工具完成检查。先看总状态和输入范围。再看强制阻断项。最后看未知项并核对两边页码证据。完整操作见 [docs/usage.md](docs/usage.md)。

检查完成后，用 CLI 读取同一份持久报告。`verify` 不带运行编号时校验最近一次运行。`show` 必须带运行编号。它先校验当前文件，再呈现报告。

```bash
uv run bidgate report verify --json
uv run bidgate report show RUN_ID --json
```

`RUN_ID` 替换为 `finish_check` 返回的运行编号，或报告文件名去掉 `.json` 后的编号。旧文件已被当前文件替换时，`show` 只返回诊断并以退出码 2 结束。它不会把旧结论当作当前结论。

## 运行测试（离线）

```bash
uv sync
uv run pytest -q
```

测试样本在 `tests/fixtures/` 下。样本中的公司、人员和金额都是虚构的，文件不可投标。测试不需要真实招标文件，不需要本地私有工具，也不调用真实模型端点。评测运行器的模式、案例名和评分方法见 [docs/evaluation.md](docs/evaluation.md)。

## 构建发行包

```bash
uv build
```

产物输出到 `dist/`。一个是源码发行包（`.tar.gz`）。一个是 wheel（`.whl`）。发布检查清单和打标签步骤见 [docs/releasing.md](docs/releasing.md)。本仓库 CI 不自动发布，没有 PyPI 发布密钥。

## 仓库结构（要点）

- `src/bidgate/`：检查引擎、范围判定、持久报告和命令行代码。
- `tests/fixtures/`：合成投标样本、假模型响应和样本生成脚本。
- [docs/usage.md](docs/usage.md)：默认 MCP 操作流程、兼容 CLI 和人工复核方法。
- [docs/architecture.md](docs/architecture.md)：处理流程、报告契约、状态和退出码。
- [docs/agent-setup.md](docs/agent-setup.md)：本地 stdio MCP 命令与 Codex、OpenCode 配置。确切配置由该文件维护，本文不重复。
- [docs/evaluation.md](docs/evaluation.md)：评测运行器、模式、案例名和留出集方法。
- [docs/feedback.md](docs/feedback.md)：已核实反馈的记录与修复流程。
- [docs/roadmap.md](docs/roadmap.md)：与 v0.1 的变化、集成状态和未证实事项。
- [docs/releasing.md](docs/releasing.md)：本地构建与发布流程。
- [docs/maintainer-workflow.md](docs/maintainer-workflow.md)：开发、交接和离线验证流程。

## 参与与报告

- 贡献流程、测试命令和样本规则见 [CONTRIBUTING.md](CONTRIBUTING.md)。
- 行为要求见 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
- 安全问题请走私有报告，不要开公开 Issue，见 [SECURITY.md](SECURITY.md)。
- 版本变更记录见 [CHANGELOG.md](CHANGELOG.md)。

提交 Issue 或 PR 时，不要粘贴 API 密钥和真实招标或投标文件内容。复现问题请使用合成样本或脱敏后的最小片段。

## 许可与第三方 notices

BidGate 代码与文档使用 MIT 许可证，见 [LICENSE](LICENSE)。

运行时依赖为 pypdfium2、Pillow 和 mcp，构建后端为 hatchling，开发与测试依赖为 pytest。它们的许可证以各自发行包内的许可证文件为准，本仓库不复制全文。`pstack/` 目录是上游 pstack 的本地副本，保留其原始许可证文件。修改该目录时请同时保留其中的许可证声明。
