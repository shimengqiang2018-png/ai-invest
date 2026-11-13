# 遗留工具归档（2026-08-23）

以下工具在系统审计中确认**零外部引用**（不被 server / 主工具链 / 技能调用），
属于一次性研究脚本或独立手动工具，因此归档到此目录保留，不参与主路径。
如后续需要重新启用，移回 `tools/` 即可（注意 `stock_screener` 依赖
`fundamentals.json` / `watchlist.json`，`grid_target_screen` 依赖
`grid_target_screen.json`，均已一并归档）。

| 文件 | 说明 |
|---|---|
| grid_er_reduce_backtest.py | 网格降风险回测（一次性研究） |
| grid_trend_filter_backtest.py | 网格趋势过滤回测（一次性研究） |
| grid_target_screen.py + grid_target_screen.json | 网格选品池研究工具（未接入系统） |
| run_enum_backtest.py | 旧枚举回测入口（被 enumerate_pool_backtest 取代） |
| monitor.py | 旧版监测（被 strategy_monitor / monitor_alert 取代） |
| stock_screener.py + fundamentals.json + watchlist.json | 独立股票筛选工具 |
| morningstar_fair_value.py | 晨星公允价值抓取（未接入） |
| fetch_etf_list.py | ETF 列表抓取（未接入） |
| video_assets.py / video_composer.py | 视频合成（未接入） |
