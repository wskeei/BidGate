# 安全报告

## 支持范围

支持范围以 [CHANGELOG.md](CHANGELOG.md) 中已经发布的版本为准。未发布的改动以默认分支（`main`）代码为准，复现问题时请注明提交号。

## 私有报告渠道

本仓库已启用 GitHub 私有漏洞报告。请通过下面的链接新建安全公告，不要为安全问题创建公开 Issue：

https://github.com/wskeei/BidGate/security/advisories/new

报告时请写清以下内容：

- 受影响的命令或组件（例如 `bidgate check` 的哪个路径）。
- 复现步骤。只用合成样本或脱敏后的最小文件，不要附真实招标或投标文件。
- 预期结果和实际结果。
- 脱敏后的日志。不要包含 `BIDGATE_MODEL_API_KEY`、真实端点密钥或文件中真实的人名、金额和证件信息。

维护者收到报告后会先确认收件，再评估影响并安排修复。修复发布后，是否公开致谢报告者由报告者决定。

## 使用中的安全注意事项

- 密钥只放在环境变量或未提交的 `.env` 文件中。`.env` 已被 `.gitignore` 忽略，提交前请运行 `git status --porcelain` 确认它不在暂存区。
- 运行 `bidgate check` 时，PDF 页面内容会发送到你配置的模型端点（`BIDGATE_MODEL_BASE_URL`）。只使用你信任的端点，并确认你有权发送所用文件。
- 不要把真实投标文件用作公开复现材料。需要举例时使用 `tests/fixtures/` 下的合成样本。
