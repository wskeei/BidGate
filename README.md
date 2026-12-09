# BidGate

PDF-first bid checker that compares a bid against the request for proposals (RFP) and reports only detected facts. Grounded findings carry page-level evidence. Findings without evidence are called out for human review.

BidGate 对照招标文件（RFP）与投标文件 PDF 做检查，并以 JSON 输出结果。有依据的结论带页码和原文片段等证据。缺少证据的条目会被明确指出并标记为需要人工复核，不会输出“通过”。无法确认（未知）或出错的条目可能没有引用，报告会写明缺少证据或错误原因。本工具供投标准备阶段自查使用，不作完整合规承诺，最终结论仍需人工确认。

## 边界

- 输入以 PDF 为准。当前命令接受一份 RFP PDF、一份投标 PDF，可选多份补充文件（addendum）PDF。附件 PDF、输入范围证明和自动保存报告属于 P0 目标契约。本检出中没有这些功能。目标契约见 [docs/roadmap.md](docs/roadmap.md)。合并后须重新核对确切标志。
- 一次运行只使用一个你配置的模型。端点地址、模型名和密钥由你通过环境变量配置。模型调用失败时，工具不会自动改用另一个模型。
- 运行检查时，PDF 页面内容会发送到你配置的模型端点。运行前请确认端点可信，并确认你有权把文件发送到该端点。
- 扫描页或图片页即使以 PNG 形式发送给模型，模型读不出内容时，相关条目仍保持待复核。发送了图片不等于证据成立。
- 仓库测试使用假模型文件和合成样本，可离线运行，不访问模型端点，不需要本地私有工具和原始语料。仓库中没有真实模型准确率结果。本仓库也没有 CA 签章验证结果。页面只能证明文件写了什么。接真实端点前，请先用合成样本运行一次检查，并逐条核对输出中的证据。

## 快速开始

要求：Python 3.12 或更高版本，[uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/wskeei/BidGate.git
cd BidGate
uv sync

cp .env.example .env
# 打开 .env，填入 BIDGATE_MODEL_NAME、BIDGATE_MODEL_BASE_URL、BIDGATE_MODEL_API_KEY（模式保持 live）
set -a; source .env; set +a

uv run bidgate check --rfp rfp.pdf --bid bid.pdf --json
```

有补充文件时，重复使用 `--addendum`：

```bash
uv run bidgate check \
  --rfp rfp.pdf \
  --bid bid.pdf \
  --addendum addendum-1.pdf \
  --addendum addendum-2.pdf \
  --json
```

加上 `--json` 后，标准输出为 JSON。把报告保存在已被 `.gitignore` 忽略的 `.bidgate/` 目录，不要保存在仓库根目录：

```bash
mkdir -p .bidgate
uv run bidgate check --rfp rfp.pdf --bid bid.pdf --json > .bidgate/check-result.json
```

Windows PowerShell 下逐个设置环境变量（不要用 `source`）：

```powershell
$env:BIDGATE_MODEL_MODE = "live"
$env:BIDGATE_MODEL_NAME = "your-multimodal-model"
$env:BIDGATE_MODEL_BASE_URL = "https://your-endpoint.example.com/v1"
$env:BIDGATE_MODEL_API_KEY = "<your-api-key>"
```

## 配置

变量名与 `src/bidgate/model.py` 实际读取的名称一致。`.env.example` 列出全部六个变量。

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `BIDGATE_MODEL_MODE` | 否 | `live`（默认）调用真实端点；`fake` 读取假模型文件，用于离线测试 |
| `BIDGATE_MODEL_NAME` | live 时是 | 模型名称 |
| `BIDGATE_MODEL_BASE_URL` | 否 | 多模态模型端点地址，按你的服务商文档填写。不设时引擎使用内置默认值 |
| `BIDGATE_MODEL_API_KEY` | live 时是 | API 密钥，只保存在本机环境变量或未提交的 `.env` 中 |
| `BIDGATE_PAGES_PER_REQUEST` | 否 | 每次模型请求最多包含的页面数。必须为正整数，默认 `20` |
| `BIDGATE_FAKE_MODEL_FILE` | fake 时是 | 假模型 JSON 文件路径，文件按角色组织响应 |

模型请求按页面分批发送，每批最多 `BIDGATE_PAGES_PER_REQUEST` 页（默认 20 页）。文件页数超过这个值时，引擎分多次请求处理同一文件。

离线测试不需要对真实端点做任何配置。测试使用假模型文件响应，不访问真实端点；你只需运行下面的 `uv run pytest -q`。

## 运行测试（离线）

```bash
uv sync
uv run pytest -q
```

测试样本在 `tests/fixtures/` 下。样本中的公司、人员和金额都是虚构的，文件不可投标。测试不需要真实招标文件、不需要本地私有工具（TypeCraft）或原始 PDF 语料，也不调用真实模型端点。

## 构建发行包

```bash
uv build
```

产物输出到 `dist/`：一个源码发行包（`.tar.gz`）和一个 wheel（`.whl`）。发布检查清单和打标签步骤见 [docs/releasing.md](docs/releasing.md)。本仓库 CI 不自动发布，没有 PyPI 发布密钥。

## 仓库结构（要点）

- `src/bidgate/`：检查引擎与命令行代码。
- `tests/fixtures/`：合成投标样本、假模型响应和样本生成脚本。
- [docs/architecture.md](docs/architecture.md)：架构说明。
- [docs/usage.md](docs/usage.md)：使用说明。
- [docs/evaluation.md](docs/evaluation.md)：评估说明。
- [docs/roadmap.md](docs/roadmap.md)：P0 和 P1 计划、目标契约与未证实事项。
- `docs/agent-setup.md`：MCP 命令 `bidgate-mcp` 与 Agent 配置说明。此文件由单独工作流维护，本文不重复其内容。
- `docs/feedback.md`：反馈闭环说明。此文件由单独工作流维护，本文不重复其内容。
- `docs/releasing.md`：本地构建与发布流程。
- `docs/maintainer-workflow.md`：日常开发与离线验证流程。

## 参与与报告

- 贡献流程、测试命令和样本规则见 [CONTRIBUTING.md](CONTRIBUTING.md)。
- 行为要求见 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
- 安全问题请走私有报告，不要开公开 Issue，见 [SECURITY.md](SECURITY.md)。
- 版本变更记录见 [CHANGELOG.md](CHANGELOG.md)。

提交 Issue 或 PR 时，不要粘贴 API 密钥和真实招标或投标文件内容。复现问题请使用合成样本或脱敏后的最小片段。

## 许可与第三方 notices

BidGate 代码与文档使用 MIT 许可证，见 [LICENSE](LICENSE)。

运行时依赖为 pypdfium2 和 Pillow，构建后端为 hatchling，开发与测试依赖为 pytest。它们的许可证以各自发行包内的许可证文件为准，本仓库不复制其全文。`pstack/` 目录是上游 pstack 的本地副本，保留其原始许可证文件；修改该目录时请同时保留其中的许可证声明。
