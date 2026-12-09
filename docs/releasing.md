# 发布 BidGate

本流程由发布者在本地手动执行：更新版本、跑离线测试、`uv build` 构建、检查产物、打标签。仓库 CI 只运行测试和构建并保存短期构建产物，不自动发布，不持有 PyPI 或 GitHub Release 的发布密钥。

## 发布前检查

在干净的 `main` 工作区按顺序执行。每一步失败都先修好再继续，不要跳过。

1. 确认工作区干净，暂存区内容可预期：

   ```bash
   git status --porcelain
   # 期望：无输出
   ```

2. 核对环境变量名。引擎实际读取的名字必须与 `.env.example` 和 `README.md` 一致；不一致时先改文档和模板，再继续发布：

   ```bash
   grep -rn "BIDGATE_" src/bidgate/model.py .env.example README.md
   ```

3. 确认私有内容没有进 Git。下面两条命令都应无输出（`git check-ignore` 第三条除外，它应列出被忽略的路径）：

   ```bash
   git ls-files | grep -E '(^|/)\.env$|tools/TypeCraft' || true
   git check-ignore -v .env tools/TypeCraft/cli.py dist/package.whl
   ```

4. 离线运行测试。测试使用合成样本，不调用真实模型端点，不读取 TypeCraft 和原始语料：

   ```bash
   uv sync
   uv run pytest -q
   # 期望：全部通过
   ```

5. 更新版本号并记录变更：

   - 修改 `pyproject.toml` 中 `[project]` 的 `version`，例如改为 `0.1.0`。
   - 确认 `[project]` 里 `readme = "README.md"` 已启用，否则构建出的元数据会缺说明。
   - 在 `CHANGELOG.md` 中把 `[Unreleased]` 段落改名为 `[X.Y.Z] - YYYY-MM-DD`，并新建空的 `[Unreleased]` 段落。

## 构建与验包

```bash
uv build
ls -la dist/
python3 -m zipfile -l dist/*.whl
tar -tzf dist/*.tar.gz
```

期望 `dist/` 里有一个 `.tar.gz`（源码包）和一个 `.whl`（wheel），且解包清单里能看到 `README.md`、`LICENSE` 和 `src/bidgate/` 的代码（wheel 里为包目录）。构建后在临时环境烟雾验证一次安装与命令行入口，再继续打标签：

```bash
uv run --isolated --no-project --with dist/*.whl bidgate check --help
```

> 烟雾验证的具体输出以引擎的 `cli` 实现为准。记录你实际运行的命令和结果，不要只记录期望结果。

## 打标签与发布

只显式暂存本版本改动的文件：

```bash
git add pyproject.toml CHANGELOG.md
git status --porcelain
git commit -m "chore(release): v0.1.0"
git tag v0.1.0
```

推送分支和标签需要单独授权，本仓库流程不会自动推送：

```bash
git push origin main
git push origin v0.1.0
```

然后由发布者手动创建 GitHub Release 并附上本地构建的产物：

```bash
gh release create v0.1.0 dist/* --generate-notes
```

发布到 PyPI 不在本流程内。仓库没有配置 PyPI 发布自动化和密钥；如需上传 PyPI，由发布者另行评审并在本机以环境变量或凭证工具提供凭据后运行 `uv publish`。不要把密钥写进仓库、CI 文件或本文件。

## 失败处理

- 不要改写已经推送的 tag，不要覆盖已经发布的产物。
- 构建或测试失败时，先在 `main` 上修复，递增版本号后按本文件重新走一遍构建和验包。
- 已经上传的产物有误时，在 Release 说明里写清问题，发布新版本，并在新版本变更日志中链接回问题版本。
- CI 里的构建产物只保留 7 天，不作为发布依据。发布必须以标签对应提交为基础，在本地重新 `uv build`。
