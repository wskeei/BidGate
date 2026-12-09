# 变更日志

本文件记录已发布版本的重要变更。格式参考 https://keepachangelog.com/zh-CN/1.1.0/ ，版本号遵循 https://semver.org/lang/zh-CN/ 。

## [Unreleased]

### 新增

- MIT 许可证（`LICENSE`）和根目录说明文档：`README.md`、`CONTRIBUTING.md`、`SECURITY.md`、`CODE_OF_CONDUCT.md`。
- GitHub 社区模板：Bug 与功能请求 Issue 模板、Pull Request 模板。
- CI 与依赖更新配置：最小权限的测试与构建流水线（已配置 ruff 时运行 lint），以及 uv 与 GitHub Actions 的 Dependabot 配置。CI 不包含发布密钥，不自动发布到 PyPI。
- 合成测试样本及生成脚本（`tests/fixtures/`）。样本中的实体与金额为虚构内容，不可投标。
- 发布手册 `docs/releasing.md`，包含本地 `uv build`、检查和打标签步骤。

### 变更

- `.gitignore`：在保留本地私有工具目录忽略规则的基础上，补充环境变量、本地交接与证据目录（`/.bidgate/`）、Python 缓存和构建产物等忽略项。`.env.example` 作为模板继续提交，真实 `.env` 不进 Git。
