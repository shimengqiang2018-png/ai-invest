# AI Invest Codex Guide

This repository contains investment research workflows, reports, and shared
validation tools. Keep compatibility with both Claude Code and Codex users.

## Project Layout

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

## Skill、MCP 与 Token 使用记录

- 首次使用某个 skill 时，说明名称和用途。
- 调用 MCP 工具前，说明服务名、工具名和用途；连续调用可合并说明。
- 每次最终回复末尾，用简短的“本轮使用”记录汇总：
  - Skills：本轮实际使用的名称及用途；没有使用则写“无”。
  - MCP：本轮实际调用的服务名、工具名及各工具调用次数；没有调用则写“无”。
  - 其他工具：Shell、网页搜索、文件编辑等，单独列出。
  - Token：本轮输入、输出、总量；如有缓存输入统计，单独注明，避免重复计入总量。
- “本轮”指一次用户请求至对应最终回复；会话累计用量需单独标注，不得当作本轮用量。
- 仅记录实际使用的能力，不将已安装、可用或仅被列出的 skill/MCP 计入。
- Token 仅使用运行时或可明确归属于当前会话、本轮的日志统计，并标明来源。
  如只能获取截至回复前的统计，注明统计截止点以及尚未包含最终回复。
  如只有累计值，仅在统计口径一致且有可靠起止值时计算本轮差值。
- 无法获取实际 Token 用量或无法确认调用次数时，明确写“不可获取”或“未确认”；
  不根据字数估算，不将缺失数据写为 0，不声称回复前的统计已包含最终回复。
- 无需为了填写汇总反复轮询日志；无法取得的完整统计可在后续回合核对。
