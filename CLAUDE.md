# AI Invest — 项目指令

## 项目概述

基于 Claude Code 的价值投资研究 Skill 合集。四大师框架：巴菲特、芒格、段永平、李录。
GitHub: xbtlin/ai-invest

> 本仓库含**两套独立子系统**，代码互不依赖，改一侧不影响另一侧：
> 1. **价值投资研究** — `skills/`、`reports/`、`codex-skills/`、`codex-prompts/`（见下文）
> 2. **动量轮动交易系统** — `modules/etf_momentum/dashboard/` + `tools/momentum_*.py` + `tools/etf_*.py` + `tests/`（见「动量交易系统」一节）

## 报告目录结构

所有报告按**公司名**建文件夹，公司相关的所有报告放在对应文件夹内：

```
reports/
├── {公司名}/                      — 公司相关报告全部放对应公司文件夹
└── *-{类型}-{YYYYMMDD}.md         — 行业 / 漏斗 / 主题 / 组合 / 多公司报告放根目录
```

## 报告命名规范

| Skill | 文件命名格式 | 示例 |
|------|---------|------|
| /investment-team | `{公司名}/` 目录内含4个视角+最终报告 | `reports/拼多多/最终报告.md` |
| /investment-research | `{公司名}-research-{YYYYMMDD}.md` | `reports/腾讯/腾讯-research-20260408.md` |
| /investment-checklist | `{公司名}-checklist-{YYYYMMDD}.md` | `reports/腾讯/腾讯-checklist-20260408.md` |
| /industry-research | `{行业名}-industry-{YYYYMMDD}.md`（根目录） | `reports/核电-industry-20260409.md` |
| /industry-funnel | `{行业名}-funnel-{YYYYMMDD}.md`（根目录） | `reports/AI算力-funnel-20260509.md` |
| /private-company-research | `{公司名}-private-{YYYYMMDD}.md` | `reports/字节跳动/字节跳动-private-20260408.md` |
| /earnings-review | `{公司名}-earnings-{期间}.md` | `reports/腾讯/腾讯-earnings-2025Q4.md` |
| /earnings-team | `{公司名}/` 目录内含4个大师视角+研究底稿+公众号文章+读者评审 | `reports/腾讯/腾讯-earnings-2025Q4.md`（公众号定稿） |
| /thesis-tracker | `{公司名}-thesis.md`（长期维护） | `reports/腾讯/腾讯-thesis.md` |
| /portfolio-review | `portfolio-latest.md`（根目录，持续更新） | `reports/portfolio-latest.md` |
| /management-deep-dive | `{公司名}-management-{YYYYMMDD}.md` | `reports/腾讯/腾讯-management-20260409.md` |

## /investment-team 文件结构

```
reports/{公司名}/
├── README.md                         — 研究框架概览+核心结论
├── 01-商业模式分析-段永平视角.md
├── 02-财务估值分析-巴菲特视角.md
├── 03-行业竞争分析-芒格视角.md
├── 04-风险管理层评估-李录视角.md
└── 最终报告.md                       — Team Lead 综合报告
```

## 投研分析核心原则（最高优先级）

- **客观、客观、客观**——所有投研分析必须基于事实和数据，严禁主观臆断
- 严格区分"事实"与"观点"：事实用数据支撑，观点必须明确标注为"观点"或"推测"
- **不预设立场**：不预设看多或看空，先摆数据、再推逻辑、最后得结论。结论必须从数据中自然推出
- 禁止使用"我认为"、"我觉得"、"显然"等主观表述，改用"数据显示"、"证据表明"、"根据XX来源"
- **呈现正反两面**：每个核心判断都必须附带反面论据（"但另一方面..."），让读者自己权衡
- 对不确定的事情诚实说"不确定"或"数据不足"，不要用推测填充确定性
- 所有skill（investment-team、investment-research、earnings-review等）在执行时都必须遵守以上原则

## 报告语言与风格

- 所有报告使用**中文**
- 风格：直接、犀利、不说废话
- 数据必须标注来源，关键数据至少2个来源交叉验证
- 估计值必须注明"估计"
- 评分使用★符号（★1-5），不含半星
- 穿插巴菲特/芒格/段永平/李录的语录点评

## GitHub 操作

- 本地克隆路径：`~/ai-invest/`
- 远程仓库：`https://github.com/xbtlin/ai-invest.git`
- 推送前先 `git pull --rebase origin main`（远程经常有新提交）
- commit message 用中文，描述清楚改了什么
- 不要推送中间过程文件（如 data_collection.md），只推最终报告

## 常用命令

### 投研侧工具

```bash
python3 tools/financial_rigor.py ...   # 市值/估值/交叉校验精确计算（Decimal）
python3 tools/report_audit.py ...      # 报告发布前审计
```

### Codex 同步（改 `skills/` 后必须执行）

```bash
python3 scripts/sync-codex-skills.py
python3 scripts/sync-codex-skills.py --check   # 只检查不写文件
```

### 推送报告到 GitHub

```bash
git add reports/xxx.md
git commit -m "添加xxx报告"
git pull --rebase origin main
git push origin main
```

## 动量交易系统（modules/etf_momentum/dashboard + tools）

本地 Web 仪表盘 + 策略脚本（信号扫描、策略监测、回测、审计、选品）。

**完整说明已移出常驻上下文**：分层结构、常用命令、测试跑法、数据流与全部约定见 `.claude/rules/momentum.md`，在改 `modules/etf_momentum/dashboard/`、`tools/momentum_*.py`、`tools/etf_*.py`、`tools/strategy_*.py`、`tests/` 前先读它。

- **数据库 schema 变更属红线**：先改 `schema_mysql.sql`，改前必须向用户确认（代码不自动迁移，表结构与 `momentum_pools`/`grid_configs` 等初始数据需人工维护）。

## 注意事项

- 市值必须手算校验：股价 × 总股本，与报告市值对比
- 货币单位要明确（港币/人民币/美元），防止混淆
- PE/ROE等指标用 tools/financial_rigor.py 精确计算
- 报告写完后主动询问是否推送到GitHub
