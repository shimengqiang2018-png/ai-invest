> 历史文档 · 2026-12-26 已下线 ETF 交易台。本页的盘前计划、盘中监控、复盘、成交登记、模型规则和旧存储说明已停用。现行功能见[模块结构](module-structure.md)。

# 513310日内联动提醒

此脚本实现2026-11-12的试行预案，只提醒，不连接券商、不提交订单、不声称经过回测。
默认每笔500份、每天一轮；创业板/海力士/三星权重60/20/20。配置在
`modules/etf_workspace/config/intraday_513310.json`。价格表过期后自动禁止新入场提醒，不能每天仅改日期沿用旧价位。
修改配置后需stop再start；进程不会热加载新的价格表。

## 启动与停止（macOS）

不需要pip依赖。仓库可以在当前路径，也可以放在`~/ai-invest`。

```sh
# 第一次先检查行情；闭市会显示closed，不会发送买卖点。
python3 modules/etf_workspace/intraday_t_monitor.py --once --dry-run

# 单独测试本机通知/声音。到macOS「系统设置→通知」确认相应应用允许通知。
python3 modules/etf_workspace/intraday_t_monitor.py --test-notification

# 后台运行；Mac必须开机、不休眠且联网。不会安装登录启动服务。
sh scripts/intraday-t-monitor.sh start
sh scripts/intraday-t-monitor.sh status
sh scripts/intraday-t-monitor.sh stop
```

配置飞书机器人后，监控默认发到飞书群。可用 `start --notify desktop` 启用 Mac 桌面通知和 Glass 提示音，或用 `start --notify console` 仅输出日志。
不会强制唤醒电脑，也不会突破勿扰模式；命令成功不等于用户已看到通知。
后台日志、去重状态和成交登记均在已被git忽略的`local/intraday-513310/`。
若在受限代理环境中出现无法停止旧测试进程的提示，请在你自己的终端运行stop/start。
新版支持`stop.request`协作停止；旧版本需要由同一用户在普通终端发送停止信号。

在本地 `.env` 中将 `FEISHU_WEBHOOK_URL` 设为飞书群机器人的完整地址。若机器人启用了签名校验，同时设置 `FEISHU_SIGN_SECRET`。也可以用 `start --notify feishu` 显式选择飞书。
不要把密钥写入策略JSON或日志；通知失败保留错误类型并在下轮重试。

## 必须手动登记真实成交

提醒不会改变脚本的持仓状态。未登记真实成交，脚本无法知道该跟踪哪一笔止盈止损。
在另一个终端执行（下列价格只是示例，必须填写实际成交价）：

```sh
# 收到买点后，你已在券商完成买入500份：
python3 modules/etf_workspace/intraday_t_monitor.py --fill buy --quantity 500 --price 3.670 \
  --request-id 20261112-buy-0001
# 后续已卖出这500份：
python3 modules/etf_workspace/intraday_t_monitor.py --fill sell --quantity 500 --price 3.705 \
  --request-id 20261112-sell-0001

# 反T：先登记卖出底仓，再登记同样数量的实际买回：
python3 modules/etf_workspace/intraday_t_monitor.py --fill sell --quantity 500 --price 3.705 \
  --request-id 20261112-sell-0002
python3 modules/etf_workspace/intraday_t_monitor.py --fill buy --quantity 500 --price 3.670 \
  --request-id 20261112-buy-0002

# 若反T未买回，且你确认转为减仓（没有产生一笔完整T利润）：
python3 modules/etf_workspace/intraday_t_monitor.py --keep-reduction --request-id 20261112-reduce-0001
```

`--request-id` 为16—80字符的幂等操作编号。网络中断或结果不确定时，请用相同编号重试同一笔成交，脚本会返回已保存的记录而不会重复扣减现金或库存。相同编号提交不同价格或数量会被拒绝。不带编号的旧命令仍然可用，但脚本会在stderr提示：重复执行会重复登记成交，重试时必须自行复用编号。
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

## 工作台的 513310 盘中反转观测

组合盘前计划根据上一交易日高低收和 ATR 冻结当天的回踩买区、卖区和最低卖价。盘中复用闭合 5 分钟线的缩量回踩突破与双峰缩量跌破形态。在组合调仓监控中，形态一经观察就保存，价格区、创业板与韩股联动、盘口等条件分别留档。价格和联动条件随后第一次同时通过时，保留该次报价与观察时刻。同一确认形态的重复轮询按信号编号去重。

记录只进入研究观察账本，键为计划上下文下的 `intraday-reversal/YYYY-MM-DD.json`。其中保留方向、形态、确认时间和价位、首次观察报价、条件首次通过时的买一/卖一，以及参照数据缺失原因。原始盘中行情仍在每日评估档案，后续可据此衡量触发后的价格表现。观测没有交易通知、纸面委托或持仓变动。

提醒包含类型、时间、价格、份额、三个方向、评分；完整数据时间戳见`events.jsonl`。
非买卖提醒包括`REFERENCE_UNAVAILABLE`、`PLAN_INVALIDATED`、`BREAKOUT_HOLD`。
这些均不是可执行买卖指令。阈值与形态规则没有经过盈利能力验证。

## 验证

```sh
python3 -m unittest discover -s tests -p 'test_intraday_t_monitor.py'
```
