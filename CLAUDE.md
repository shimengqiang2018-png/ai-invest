# AI Invest — 项目指令

## 项目概述

基于 Claude Code 的价值投资研究 Skill 合集。四大师框架：巴菲特、芒格、段永平、李录。

> 本仓库含**两套独立子系统**，代码互不依赖，改一侧不影响另一侧：
> 1. **价值投资研究** — `skills/`、`reports/`、`codex-skills/`、`codex-prompts/`（见下文）
> 2. **DBP 策略与股票数据工作台** — `modules/etf_workspace/`（原 ETF 交易台已下线）

## 投研分析核心原则（最高优先级）

- **客观、客观、客观**——所有投研分析必须基于事实和数据，严禁主观臆断
- 严格区分"事实"与"观点"：事实用数据支撑，观点必须明确标注为"观点"或"推测"
- **不预设立场**：不预设看多或看空，先摆数据、再推逻辑、最后得结论。结论必须从数据中自然推出
- 禁止使用"我认为"、"我觉得"、"显然"等主观表述，改用"数据显示"、"证据表明"、"根据XX来源"
- **呈现正反两面**：每个核心判断都必须附带反面论据（"但另一方面..."），让读者自己权衡
- 对不确定的事情诚实说"不确定"或"数据不足"，不要用推测填充确定性
- 所有skill（investment-team、investment-research、earnings-review等）在执行时都必须遵守以上原则

> 报告目录结构、文件命名规范、/investment-team 文件布局与报告语言风格见 `report-conventions` skill。

## GitHub 操作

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

## 动量计算

原 `modules/etf_momentum/` 动量轮动系统已下线；底层动量计算方式保留在 `tools/momentum_calcs.py`。

## 注意事项

- 市值必须手算校验：股价 × 总股本，与报告市值对比
- 货币单位要明确（港币/人民币/美元），防止混淆
- PE/ROE等指标用 tools/financial_rigor.py 精确计算
- 报告写完后主动询问是否推送到GitHub
