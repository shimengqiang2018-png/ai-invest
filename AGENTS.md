# AI Invest Codex Guide

This repository contains investment research workflows, reports, and shared
validation tools. Keep compatibility with both Claude Code and Codex users.

## Project Layout

- `modules/etf_workspace/`: DBP 策略台与共享登录入口；历史研究保留在 `research/`。
- 模块自有配置、页面、测试、数据进入所属模块；`tools/`只保留公共能力。

- `skills/*.md`: Claude Code slash-command source files.
- `codex-skills/*/SKILL.md`: Codex skill packages. Most are generated from
  `skills/*.md`; Codex-only hand-written packages are allowed when clearly
  marked and no same-named `skills/*.md` source exists.
- `codex-prompts/*.md`: generated Codex custom prompts for slash-command
  style entry points. These are a compatibility layer; skills remain preferred.
- `tools/*.py`: shared financial validation and data tools used by both systems.
- `reports/`: research outputs. Do not rewrite unrelated reports while changing
  tooling or skills.
- `scripts/sync-codex-skills.py`: regenerates Codex skills from `skills/*.md`.
- `scripts/install-codex-skills.sh` / `scripts/install-codex-skills.bat`:
  installs Codex skills locally.
- `scripts/install-codex-prompts.sh` / `scripts/install-codex-prompts.bat`:
  installs generated Codex slash prompts locally.
- `scripts/install-claude-commands.sh` / `scripts/install-claude-commands.bat`:
  installs Claude Code commands locally.

## Compatibility Rules

- Treat `skills/*.md` as the canonical workflow source.
- After changing any file in `skills/`, run:
  `python3 scripts/sync-codex-skills.py`
- If slash prompt compatibility is needed, also run:
  `python3 scripts/sync-codex-prompts.py`
- Do not manually edit generated `codex-skills/*/SKILL.md` unless also updating
  the corresponding source in `skills/`.
- For Codex-only hand-written packages under `codex-skills/`, keep them clearly
  marked as Codex-only and do not create a same-named `skills/*.md` file unless
  intentionally adopting the workflow for Claude Code too.
- Keep tool paths compatible with the documented checkout path:
  `~/ai-invest/tools/...`
- Keep `CLAUDE.md` for Claude Code behavior and this `AGENTS.md` for Codex
  behavior.

## Research Quality Rules

- Before starting any research, run the `date` command to confirm today's
  date. Treat that date as the baseline for "latest" data (prices, market cap,
  most recent filings), and state the data cutoff date in the report header.
  Never assume the current date from training data.
- Financial data must come from at least two independent sources when the skill
  requires verification.
- Use exact arithmetic tools for market cap, valuation, cross-source checks, and
  scenario analysis:
  `python3 tools/financial_rigor.py ...`
- Use report audit tooling before treating generated research as publishable:
  `python3 tools/report_audit.py ...`
- Clearly label low-confidence conclusions, incomplete data, and source gaps.
- This project is for learning and research, not investment advice.

## 生产环境行情数据约束

- 生产主机无 VPN，境外数据源（CBOE / Yahoo / CNBC / FRED / 新浪美股 / VIXTerm / ECB 等）存在不可达、403、超时或返回口径变化的风险。开发机经 VPN 的探测结果只用于排查，不能证明生产可用。
- 新增数据源、变更解析或调整切源顺序时，必须在生产服务器以 DBP 服务用户、服务环境和目标版本逐项验证主备来源；自动切源成功不等于原来源可用。验收步骤见 `docs/dbp-source-probe.md`。
- 预取与盘前实现必须保留可验证的备用源、来源标记和原始响应证据，禁止跨接口或跨源拼接分钟及海外序列。休市日能访问不能证明交易日 08:15 已更新。

## Editing Rules

- Preserve existing report files unless the task specifically asks to change
  them.
- Keep changes scoped to the requested skill, tool, script, or documentation.
- Before finishing a skill/tool change, run the relevant syntax or generation
  check. For compatibility changes, run:
  `python3 scripts/sync-codex-skills.py`
- To verify generated Codex artifacts are current without rewriting files, run:
  `python3 scripts/sync-codex-skills.py --check`
  and, when slash prompts are relevant:
  `python3 scripts/sync-codex-prompts.py --check`

## 外部 Agent 异步协作

- 调用 Claude Code 时，默认沿用环境已配置的 DeepSeek 模型，无需就模型选择再次确认，也无需改用 Anthropic 登录。只有用户明确指定其他模型时才覆盖默认配置。
- 派发 WorkBuddy、Claude 等外部 Agent 任务时，采用异步执行，保存任务标识、执行状态、过程日志及结果位置。
- 派发后继续并行处理不依赖外部结果的工作，并在稍后主动查询执行状态、获取和核对结果。
- 后续步骤依赖外部结果时，使用等待接口衔接，取得所需结果后继续执行。

## Skill 与 MCP 使用记录

- 首次使用某个 skill 时，说明名称和用途。
- 调用 MCP 工具前，说明服务名、工具名和用途；连续调用可合并说明。
- 每次最终回复末尾，用简短的“本轮使用”记录汇总：
  - Skills：本轮实际使用的名称及用途；没有使用则写“无”。
  - MCP：本轮实际调用的服务名、工具名及各工具调用次数；没有调用则写“无”。
  - 其他工具：Shell、网页搜索、文件编辑等，单独列出。
- “本轮”指一次用户请求至对应最终回复。
- 仅记录实际使用的能力，不将已安装、可用或仅被列出的 skill/MCP 计入。
- 汇总不包含 Token 用量、统计口径、“不可获取”或“未确认”等字样；
  用户已要求全局去掉该输出，也不要为了统计 Token 去轮询日志。

## 编码规则

- 代码实现要足够优雅
- 业务真正跑通
- 充分复用项目已有的基建
- 不要写一些无用的测试
