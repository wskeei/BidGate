# 记录已确认反馈并准备独立 worktree

本文说明如何把一条已核实的漏检或误检记录为类型化元数据，并用该记录准备独立修复 worktree。脚本只读操作者指定的记录文件、`tests/fixtures/` 下的合成文件和本地 Git 对象。脚本不访问网络，不调用模型服务，不推送，也不合并。

不要把真实招标文件、真实投标文件、真实片段或真实来源名称写进记录。记录只引用仓库内的合成文件路径和哈希。

## 前置条件

在仓库根目录运行本文命令。前置条件是本地已检出目标仓库，`git` 和 `python3` 可用。合成用例已经存在于 `tests/fixtures/` 中。修复用 worktree 目录在仓库外，且该目录已经存在。

## 1. 核实问题并做成合成用例

先人工核实引擎结论与预期结论不一致。预期和实际必须是 `pass` 与 `fail` 的一对。

| 记录类型 | 实际结论 `observed` | 预期结论 `expected` |
| --- | --- | --- |
| `miss`（漏检） | `pass` | `fail` |
| `false_alarm`（误检） | `fail` | `pass` |

如果只有真实文件能显示问题，先按[架构说明](architecture.md)的反馈闭环把问题做成 `tests/fixtures/` 下的合成用例和复现测试。记录只引用合成用例。只涉及 `unknown` 或覆盖不足的问题不使用本文记录格式。那些问题仍按合成夹具和验收测试处理。

## 2. 生成 case 哈希

运行下例命令生成 `case` 字段。命令中的三个路径替换为合成招标文件、合成投标文件和假响应文件。

```bash
python3 scripts/feedback/feedback.py hash --repo . \
    --rfp tests/fixtures/rfp.pdf \
    --bid tests/fixtures/bid_over_limit.pdf \
    --spec tests/fixtures/fake_responses/over_limit.json
```

你会看到一个 JSON 对象。对象中有 `rfp`、`bid`、`spec` 三项。每项有仓库相对路径 `path` 和 64 位小写十六进制 `sha256`。把该对象原样放入记录的 `case` 字段。

## 3. 填写反馈记录

记录是单个 JSON 文件。本地草稿可放在已被忽略的 `.bidgate/feedback/<id>.json`。合成用例和复现测试就绪后，把记录放入已跟踪的 `scripts/feedback/records/<id>.json`。已跟踪记录会被 `tests/test_feedback_workflow.py` 在离线测试中验证。

下例是填写模板，不得直接提交。`sha256` 和 `known_bad_revision` 替换为实际值。`observed` 由操作者填写核实时的实际结论。

```json
{
  "schema_version": 1,
  "id": "fb-over-limit-001",
  "kind": "miss",
  "status": "confirmed",
  "summary": "Synthetic over-limit bid passes price_limit at the base.",
  "case": {
    "rfp": {"path": "tests/fixtures/rfp.pdf", "sha256": "<64 位小写十六进制>"},
    "bid": {"path": "tests/fixtures/bid_over_limit.pdf", "sha256": "<64 位小写十六进制>"},
    "spec": {"path": "tests/fixtures/fake_responses/over_limit.json", "sha256": "<64 位小写十六进制>"}
  },
  "expected": {
    "rule_id": "price_limit",
    "status": "fail",
    "reasons": ["price_exceeds_limit"],
    "pages": {"rfp": [2], "bid": [2]}
  },
  "observed": {
    "rule_id": "price_limit",
    "status": "pass",
    "reasons": [],
    "pages": {"bid": [2]}
  },
  "known_bad_revision": "<40 位提交哈希>",
  "verification": {
    "command": ["uv", "run", "--locked", "pytest", "-q",
                "tests/test_cli.py::test_over_limit_price_fails_with_amounts_and_pages"]
  }
}
```

字段约束如下。

| 字段 | 约束 |
| --- | --- |
| `schema_version` | 必须为整数 `1`。 |
| `id` | 3 至 64 个字符。首字符为小写字母。其余字符为小写字母、数字或连字符。末字符不是连字符。 |
| `kind` | 只能为 `miss` 或 `false_alarm`，且必须与 `expected`、`observed` 的结论对一致。 |
| `status` | 只能为 `confirmed`。 |
| `summary` | 10 至 160 个字符。不得含引号、绝对路径、相对路径回退、网址、邮箱或密钥词。 |
| `case.rfp`、`case.bid` | 路径必须在 `tests/fixtures/` 下并以 `.pdf` 结尾。 |
| `case.spec` | 路径必须在 `tests/fixtures/` 下并以 `.json` 结尾。 |
| `case.*.sha256` | 必须与 `--repo` 检出中对应文件的当前哈希一致。 |
| `expected`、`observed` | `rule_id` 必须相同。`pass` 的 `reasons` 必须为空。`fail` 的 `reasons` 必须非空。`expected.pages` 必须至少给出一个页码。页码只能用 `rfp` 或 `bid` 为键，且必须为递增的正整数。 |
| `known_bad_revision` | 必须是完整的 40 位提交哈希，且该提交存在于 `--repo` 仓库中。 |
| `verification.command` | 必须是字符串列表。前四项必须为 `uv`、`run`、`--locked`、`pytest`。其余参数只能为 `-q` 或 `tests/` 下的路径及测试节点。不得含 shell 元字符。 |

记录不允许未声明的字段。

## 4. 验证记录

运行下例命令验证记录。把 `<record>` 替换为记录文件路径。

```bash
python3 scripts/feedback/feedback.py validate <record> --repo .
```

验证通过时输出 `valid: <id> (<kind>, confirmed)`，退出码为 0。验证失败时退出码为 2，每条错误写明字段位置。脚本会逐项核对哈希、提交存在性、结论对一致性和命令参数。脚本不会重跑引擎。操作者负责保存核实时的实际输出依据，且不得把真实输出放入仓库。

## 5. 预览 worktree 计划

运行下例命令预览计划。把 `<worktrees-dir>` 替换为仓库外已存在的目录。

```bash
python3 scripts/feedback/feedback.py prepare <record> --repo . \
    --worktrees-dir <worktrees-dir>
```

不加 `--execute` 时脚本只打印计划，不创建任何文件。输出给出三项内容。第一项是 `git worktree add` 命令。分支名为 `bidgate/feedback-<id>`。第二项是基点提交，即 `known_bad_revision`。第三项是两条标记之间的 OpenCode 提示词。提示词第一行要求读取新 worktree 中的 `pstack/skills/poteto-mode/worker.md`。

目标目录已存在或分支已存在时，命令以退出码 2 停止。目标目录位于仓库内时，命令同样停止。

## 6. 显式创建 worktree

确认计划无误后，再运行同一命令并加上 `--execute`。

```bash
python3 scripts/feedback/feedback.py prepare <record> --repo . \
    --worktrees-dir <worktrees-dir> --execute
```

此时脚本运行 `git worktree add`，从已知问题版本创建分支和独立 worktree。成功时输出 `created: yes`。新 worktree 的 `HEAD` 为 `known_bad_revision`。新分支没有上游。脚本不会自动运行 OpenCode，不推送，也不合并。需要单独保存提示词时，加 `--prompt-out <path>`。脚本只把提示词正文写入该路径。

## 7. 运行已批准的 OpenCode 提示词

在仓库根目录运行下例命令。把第 5 步打印的提示词正文放入引号内。

```bash
opencode run --model 'opencode/muse-ember-1.1-free#max' '<提示词正文>'
```

该模型或 `max` 级别不可用时，按 `AGENTS.md` 报告阻碍并等待恢复或用户授权变更。不要静默替换其他模型。

## 8. 在新 worktree 中修复并验收

修复在第 6 步创建的 worktree 中进行。先在基点版本上运行记录中的复现测试，确认该测试因记录所述原因失败。再做最小修复。运行记录中的验证命令。随后在新 worktree 的仓库根目录运行完整离线测试和 Ruff。

```bash
uv run --locked pytest -q
uvx --from ruff==0.17.6 ruff check --isolated --select E4,E7,E9,F src tests
```

若改动包含 `scripts/feedback/` 下的 Python 文件，在第二条命令的路径列表中追加 `scripts/feedback`。只提交已审查的文件。提交信息写清做了什么。修复分支只保存在本地。不推送、不合并。后续独立审查、CI 和合并按 `AGENTS.md` 与[维护者工作流](maintainer-workflow.md)执行。

## 限制

- 本文只记录 `pass` 与 `fail` 结论不一致的情况。`unknown`、覆盖不足和证据被拒仍按合成夹具与验收测试处理。
- 验证程序不重跑已知的坏版本，也不证明 `observed` 与真实引擎输出一致。它只证明记录自洽、哈希与当前检出一致、提交存在。
- `prepare` 只调用本地 `git worktree add`。它不访问网络，不调用模型，不推送，不合并。
- 路径在 `tests/fixtures/` 之外的记录会被拒绝。脚本不会读取真实投标文件或私有语料。
