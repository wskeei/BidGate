# BidGate 开发规范

BidGate 的开发任务统一使用项目内的 [pstack](pstack/README.md)。开始功能开发、修复缺陷、重构、性能优化、代码审查或技术排查时，先读取 [poteto-mode](pstack/skills/poteto-mode/SKILL.md)，再按任务选择并读取对应的 [playbook](pstack/skills/poteto-mode/playbooks/)。即使任务没有显式调用该技能，也从这里开始。

## 编码与验收

1. 所有代码编写和修改都交给 OpenCode，包括功能实现、修复、重构和测试代码。使用 Muse Ember 1.1 max，思考强度固定为 `max`。从项目根目录运行 `opencode run --model 'opencode/muse-ember-1.1-free#max' '<任务说明>'`。该模型或 `max` 不可用时，报告阻碍并等待恢复或用户授权变更，不要静默替换其他模型。
2. 委派时，给 OpenCode 提供改动范围、验收标准和本地 `poteto-mode`、对应 playbook 的路径。OpenCode 与 Codex 各自在所负责的步骤中读取并使用 `poteto-mode` 和 playbook 引用的相关技能与工程原则。
3. Codex 只负责验收。独立审查实际差异，运行与改动相符的测试、复现步骤或实际操作。验收发现的问题交回 OpenCode 修复，再复验。交付时说明验证结果和尚未验证的部分。

编码分工和模型设置以本节为准。遇到 Cursor 专有操作时，用当前环境的等效工具完成同一检查。发布、合并和部署按任务授权执行。

## 委派与续作

1. 每次委派 OpenCode 时，任务说明必须明确列出本地 `poteto-mode` 路径、对应 playbook 路径、任务相关 pstack 技能路径、改动范围、验收命令、未决事项、仓库与工作树路径和分支。细则和续作恢复顺序见 [维护者工作流](docs/maintainer-workflow.md)。
2. 多阶段作业中断、更换执行者或上下文压缩后，先读本文件和维护者工作流，再运行 `git status` 与 `git log`，并读取 `.bidgate/handoff.md`（如存在）。未完成的私有进度只写入这个本地忽略文件。稳定决定写入已跟踪的文档、测试或 ADR。日常单步作业不必每回合写交接。

本地副本固定为上游 [pstack 0.15.51](https://github.com/cursor/plugins/tree/e8c120c934bfba4e95da2644a9fa573181c92bff/pstack)。

## Git 规则

每个已验证里程碑后做一次本地 Git 提交，提交信息写清做了什么；只显式暂存该里程碑的文件。TypeCraft、私有输入 PDF、凭据和本地生成报告不进提交。`.bidgate/handoff.md` 只保存在本地，不纳入提交。
