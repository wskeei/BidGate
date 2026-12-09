# BidGate 开发规范

BidGate 的开发任务统一使用项目内的 [pstack](pstack/README.md)。开始功能开发、修复缺陷、重构、性能优化、代码审查或技术排查时，先读取 [poteto-mode](pstack/skills/poteto-mode/SKILL.md)，再按任务选择并读取对应的 [playbook](pstack/skills/poteto-mode/playbooks/)。即使任务没有显式调用该技能，也从这里开始。

## 项目目标与运行模型

BidGate 是可由 AI 调用的投标审查项目。用户把招标文件和最终投标文件交给 AI，得到结构化证据、未知项和可执行的修改结果。项目长期目标是减少可避免的废标风险。它不保证不废标，也不替代正式评审。

核心引擎拥有判断权。引擎只运行一个已配置的运行时模型做抽取，再用本地确定性检查得出结论。Codex 和 OpenCode 负责编排、调用 CLI、呈现证据并衔接人工复核。适配器不改写引擎结论。

自迭代闭环如下。经核实的漏检或误检先脱敏为可复现夹具和验收测试。再做范围受限的改动、独立审查、GitHub CI、PR 审查和发布。稳定决定写入本文件、已跟踪文档、测试或 ADR，使其跨越上下文压缩。架构和契约见 [架构说明](docs/architecture.md)。

并行按可分离程度扩展。使用文件互不重叠的 Git worktree 和多个 OpenCode 代理。可在工作量、资源、限流和集成能力允许时扩展到数十个或上百个代理。这是长期目标，不表示当前已经达到该规模。同一文件同一时刻只有一个写入者。保持小而可核查的本地提交。合并经过独立审查和 CI。无法分离、资源不足或集成能力不足时减少并行。不做未经验证的推广。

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
