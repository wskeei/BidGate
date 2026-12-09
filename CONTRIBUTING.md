# 参与贡献

开始前请先读 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。提交代码、Issue 或 PR 前，请确认没有带入密钥和真实招标或投标文件内容。

## 环境

要求：Python 3.12 或更高版本，[uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/wskeei/BidGate.git
cd BidGate
uv sync
uv run pytest -q
```

测试完全离线运行。测试不需要真实模型端点，不需要本地私有工具（TypeCraft），也不需要原始 PDF 语料。

## 基本流程

1. 从默认分支切出工作分支：

   ```bash
   git switch -c feat/<short-name>
   # 修缺陷时用 fix/<short-name>
   ```

2. 修改代码或文档。
3. 运行与改动相符的验证并记录结果：

   ```bash
   uv run pytest -q
   ```

4. 按里程碑提交。提交信息用 `type(scope): subject` 格式，例如：

   ```text
   feat(check): report missing evidence as needs-review
   fix(pdf): keep page numbers when text extraction is partial
   docs: document the --addendum flag
   ```

5. 只显式暂存本里程碑的文件，不要顺手带入工作区里的其他改动：

   ```bash
   git add <file1> <file2>
   git status --porcelain
   ```

6. 开 PR 时按 PR 模板填写改动范围、验证命令和结果，并单独说明未验证的部分。

## 测试样本规则

- `tests/fixtures/` 下只放合成样本。公司、人员、金额、证件和印章信息必须是虚构的，样本文件不可投标。
- 不要提交真实招标文件、真实投标文件、个人信息或本地原始语料。本地私有工具（TypeCraft）和原始语料必须留在 Git 之外。
- 重新生成合成 PDF 样本：

  ```bash
  uv run --isolated --no-project --with reportlab --with pillow \
    python3 -B tests/fixtures/generate_fixtures.py
  ```

  生成后检查 `git status --porcelain`，只暂存预期的样本文件变更。

## Lint

CI 使用固定版本 ruff 运行下面的命令，检查范围是 `src` 和 `tests`，规则集是 `E4,E7,E9,F`。本地验证时运行同一条命令：

```bash
uvx --from ruff==0.17.6 ruff check --isolated --select E4,E7,E9,F src tests
```

修改规则集或 ruff 版本时，请同时更新 CI、本文档和根目录之外的发布说明（如有引用），并在 PR 里说明。

## 安全问题

发现密钥泄漏、任意文件读取或可被利用的缺陷时，不要开公开 Issue。按 [SECURITY.md](SECURITY.md) 的私有渠道报告。报告里只写合成样本和脱敏日志，不要粘贴真实 `BIDGATE_MODEL_API_KEY`。

## 维护者流程

本地开发、离线验证和分支协作的日常流程见 [docs/maintainer-workflow.md](docs/maintainer-workflow.md)。发布前检查和打标签步骤见 [docs/releasing.md](docs/releasing.md)。两份文档与本文档冲突时，以实际运行的命令结果为准，并在 PR 里指出冲突。

## 提交前清单

- `uv run pytest -q` 通过，或已在 PR 中说明未通过的原因。
- 新增样本是虚构的合成内容，没有真实文件和个人信息。
- `git status --porcelain` 中只有本里程碑预期的文件。
- `.env`、构建产物（`dist/`）和缓存没有进入暂存区。可用 `git check-ignore -v .env dist/x.whl` 核对。
