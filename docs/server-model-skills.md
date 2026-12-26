> 历史文档 · 2026-12-26 已下线 ETF 交易台。本页的盘前计划、盘中监控、复盘、成交登记、模型规则和旧存储说明已停用。现行功能见[模块结构](module-structure.md)。

# 服务器模型 Skill 接入

## 范围与位置

盘前自动计划和盘后逐标的复盘均加载 `financial-data`、`investment-analyzer`、`portfolio-review`。
部署快照：`/opt/ai-invest-intraday/current/modules/etf_workspace/model-skills/`，每项原始 `SKILL.md` 保留；
`manifest.json` 保存每个规则、参考文件和脚本的 SHA256 及整项版本。
本地来源是用户的 `~/.codex/skills/`。不上传 data/cache、环境文件、密钥或本地研究缓存。

适配器：`modules/etf_workspace/model_skills.py`。只有固定白名单可加载，逐文件校验，拒绝路径越界、符号链接、缺失和内容篡改；
只读服务账号可读取发布目录。不会把 skill 文件通过 Nginx 对公网暴露。
目前运行的是普通模型 API，并非完整 Codex Agent；不自动执行原文要求的 Shell、搜索、MCP、子 Agent 或读写文件。
Python 脚本和 references 随包保留，但本适配器仅加载 SKILL.md，审计明确区分“可用资源”和“实际加载”。
没有安装不需要的第三方依赖，也不声称附带脚本已经执行。

## 实际调用

- 盘前：08:55任务开始，在09:10截止前，将三个原始规则文件及ETF适配约束加入模型请求。结合已有双源行情、周线/日线量价、新闻、持仓、现金和程序预算；模型输出仍经过原候选、资金和风险校验。
- 盘后：15:15任务按标的独立请求，提供该标的信号与分时核对、真实/模拟统计，以及可获得的组合汇总和该标的持仓。只作定性解释，不改统计，不跨标的复用价格。
- 来源、截止时间和缺口采用financial-data方法；可复现指标和缺失项说明采用investment-analyzer方法；资金与集中风险采用portfolio-review方法。
- 这是明确限范围的规则使用，不是执行完整股票估值/长期组合研究。没有PE分位、财报、宏观输入时，不补造评分和估值。
- 原文静态例子、佣金和长期配置比例不会覆盖用户设置。现有万0.5/最低0.2佣金、账户风险预算、新版威科夫周线方向与盘中实时门槛继续由程序约束。

## 审计与数据库

成功返回的模型元数据新增 `skill_usage`：适配器版本、阶段、加载状态、每项名称/版本/规则校验值、适配范围、加载资源、可用资源、未执行工具和局限。
该记录证明规则已进入请求，不证明模型完全遵守每条规则，也不证明交易有效。

- 盘前：数据库文档 `analysis/<日期>/runs/<analysis_id>-model-attempt-N.json`、`-model.json`、最终报告和各计划 `analysis.skill_usage`。
- 盘后：数据库 `reviews/<日期>.json` 及不可覆盖的带时间运行记录中，`model.per_asset[].skill_usage`；`review_model_audit[]` 同时记录规则版本、原始回复和采纳/拒绝结果。
- 所有读写经现有 `trading_storage` 层，继续使用SQLite schema v1，不新增散落SQL。
- 复盘模型策略版本4，缓存指纹包含规则与适配器版本。规则改变会重算模型解读，原始行情、判断和成交不改写。
- Skill文件缺失/损坏时盘前不发布计划；盘后保存确定性统计与 `model_error`，不请求缺损规则下的模型。

页面盘前生成信息展示已加载的skill名称，复盘展示本标的加载名称和版本短码；审计完整版本以数据库为准。
旧报告不补写“已使用skill”，需看下一次生成结果或明确标注的验证预览。

## 更新、验证与部署

```sh
python3 scripts/package-modules/etf_workspace/model-skills.py
python3 scripts/package-modules/etf_workspace/model-skills.py --check
PYTHONPATH=tools:tests python3 -m unittest test_model_skills test_daily_trading test_signal_chart_review
node --check modules/etf_workspace/static/app.js
```

打包更新文件时必须同时包含 `modules/etf_workspace/model-skills/`、`modules/etf_workspace/model_skills.py`、两处调用代码和测试。
按 [服务器运维文档](intraday-t-server.md) 的独立release、服务器测试、原子切换和健康检查流程发布；
仅修改本地skill不自动改变线上规则，需重新打包和部署。升级前检查新规则，不开放模型任意执行能力。
