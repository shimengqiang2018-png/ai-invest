# 513310日内联动提醒

此脚本实现2026-11-12的试行预案，只提醒，不连接券商、不提交订单、不声称经过回测。
默认每笔500份、每天一轮；创业板/海力士/三星权重60/20/20。配置在
`config/intraday_513310.json`。价格表过期后自动禁止新入场提醒，不能每天仅改日期沿用旧价位。
修改配置后需stop再start；进程不会热加载新的价格表。

## 启动与停止（macOS）

不需要pip依赖。仓库可以在当前路径，也可以放在`~/ai-invest`。

```sh
# 第一次先检查行情；闭市会显示closed，不会发送买卖点。
python3 tools/intraday_t_monitor.py --once --dry-run

# 单独测试本机通知/声音。到macOS「系统设置→通知」确认相应应用允许通知。
python3 tools/intraday_t_monitor.py --test-notification

# 后台运行；Mac必须开机、不休眠且联网。不会安装登录启动服务。
sh scripts/intraday-t-monitor.sh start
sh scripts/intraday-t-monitor.sh status
sh scripts/intraday-t-monitor.sh stop
```

默认Mac桌面通知和Glass提示音，同时输出终端与JSONL日志。仅日志可用`start --notify console`。
不会强制唤醒电脑，也不会突破勿扰模式；命令成功不等于用户已看到通知。
后台日志、去重状态和成交登记均在已被git忽略的`local/intraday-513310/`。
若在受限代理环境中出现无法停止旧测试进程的提示，请在你自己的终端运行stop/start。
新版支持`stop.request`协作停止；旧版本需要由同一用户在普通终端发送停止信号。

企业微信是可选项，默认不会向群或他人发送。若确认现有Webhook/接收人就是希望收到提醒的对象，
先按`tools/wecom_notify.py`说明设置`.env`，再使用`start --notify wecom`。
不要把密钥写入策略JSON或日志；通知失败保留错误类型并在下轮重试。

## 必须手动登记真实成交

提醒不会改变脚本的持仓状态。未登记真实成交，脚本无法知道该跟踪哪一笔止盈止损。
在另一个终端执行（下列价格只是示例，必须填写实际成交价）：

```sh
# 收到买点后，你已在券商完成买入500份：
python3 tools/intraday_t_monitor.py --fill buy --quantity 500 --price 3.670
# 后续已卖出这500份：
python3 tools/intraday_t_monitor.py --fill sell --quantity 500 --price 3.705

# 反T：先登记卖出底仓，再登记同样数量的实际买回：
python3 tools/intraday_t_monitor.py --fill sell --quantity 500 --price 3.705
python3 tools/intraday_t_monitor.py --fill buy --quantity 500 --price 3.670

# 若反T未买回，且你确认转为减仓（没有产生一笔完整T利润）：
python3 tools/intraday_t_monitor.py --keep-reduction
```

同一轮只支持一次入场和同数量完整出场，不支持加码、拆单、跨轮混记。
成交登记会计算双边佣金`max(金额×0.00005, 0.20)`，不计算其他费用或原底仓浮亏。
请勿在真实runtime中用虚构成交测试；测试使用`--runtime /tmp/自选目录`。
即使策略日期已过，登记着的T仓仍会在有新鲜ETF报价时继续提醒退出。
重启不清空成交和当日轮次；状态损坏直接停机，不假设空仓。

## 行情与信号口径

- 腾讯：513310、创业板指399006的实时快照和5分钟线。
- Naver：海力士000660、三星电子005930的1分钟线，按韩国时区转换后聚合完整5分钟线。
  主源失败才使用Yahoo的000660.KS、005930.KS；每轮日志记录实际来源。
- Yahoo时间戳是K线起点，转换成终点后与腾讯闭合K线对齐；未完成K线不参与确认。
- 强/弱：最近四根连续闭合5分钟K线，最后收盘相对MA3和15分钟收益同向；否则中性。
- 评分：60×创业板方向+20×海力士方向+20×三星方向；方向取-1/0/1。
- 买点：评分≥60，价格在买区，四根线形成「低点→反弹→缩量回踩不破→收盘突破反弹高点」。
- 反T卖点：评分≤-60，曾触卖区，出现双峰量减且收盘跌破峰间低点，现价仍不低于卖出底线。
- 成交量比较使用同长度的三根K线。原文中的“主力吸筹/洗盘”没有被编码成信号。
- 默认09:45—14:20允许新信号，午间暂停；14:45提示处理尚未结束的T仓。
- 日内跳空超过1%禁止新入场；保留已登记T仓的止盈止损提醒。
- 价格止盈止损依据最新ETF报价，独立于韩国数据是否可用。
- 韩股或创业板报价超120秒、最新闭合线超390秒、窗口不同步、午休断档时禁止新增信号。
  免费接口没有实时性承诺，Yahoo备用数据实测可能延迟15—20分钟或不可用；脚本不会把延迟报价当实时。
  若显示reference_unavailable，需接入可靠实时韩股数据，不能直接放宽时效阈值冒充实时。
- 没有可靠自动核实重大新闻、IOPV/溢价和停复牌公告，开盘前仍需人工检查。
  周末跳过；交易所节假日/停牌依靠当天新鲜报价和成交K线拦截，不内置完整节假日日历。

提醒包含类型、时间、价格、份额、三个方向、评分；完整数据时间戳见`events.jsonl`。
非买卖提醒包括`REFERENCE_UNAVAILABLE`、`PLAN_INVALIDATED`、`BREAKOUT_HOLD`。
这些均不是可执行买卖指令。阈值与形态规则没有经过盈利能力验证。

## 验证

```sh
python3 -m unittest discover -s tests -p 'test_intraday_t_monitor.py'
```
