> 历史文档 · 2026-12-26 已下线 ETF 交易台。本页的盘前计划、盘中监控、复盘、成交登记、模型规则和旧存储说明已停用。现行功能见[模块结构](module-structure.md)。

# 每日交易工作台：服务器运维与部署

核对时间：2026-11-12（北京时间）。服务器 `8.133.225.219`，入口 <https://8.133.225.219/>。
Alibaba Cloud Linux 3；运行时 `/usr/bin/python3.11`（3.11.13）；服务用户 `ai-invest-monitor`，不以 root 运行业务。

2026-11-12 19:21发布v6量价版本，服务器173项测试、1820轮只读回放、健康与数据库检查通过。今天已收盘计划保留原版本，后续自动计划使用v6；新结构保持影子观察。实施及验证细节见[量价v6说明](wyckoff-v6-implementation.md)。

## 代码和数据位置

| 用途 | 服务器绝对路径 |
| --- | --- |
| 当前生效代码（符号链接） | `/opt/ai-invest-intraday/current` |
| 独立发布版本 | `/opt/ai-invest-intraday/releases/` |
| 本次发布的版本 | `/opt/ai-invest-intraday/releases/20261114-513310-capacity-v1`，实际生效路径以`readlink -f current`为准 |
| 前端页面 / 脚本 / 样式 | `/opt/ai-invest-intraday/current/modules/etf_workspace/static/` |
| Web 后端 | `/opt/ai-invest-intraday/current/modules/etf_workspace/intraday_web.py` |
| 实时监控入口 | `/opt/ai-invest-intraday/current/modules/etf_workspace/intraday_plan_runner.py` |
| 自动计划 / 收盘复盘 | `/opt/ai-invest-intraday/current/modules/etf_workspace/daily_plan_generator.py`、`modules/etf_workspace/daily_trade_review.py` |
| 数据库访问层 | `/opt/ai-invest-intraday/current/modules/etf_workspace/storage/` |
| 初始种子配置（不是每日计划编辑入口） | `/opt/ai-invest-intraday/current/modules/etf_workspace/config/intraday_513310.json` |
| 运行数据根目录 | `/var/lib/ai-invest-intraday/` |
| 权威 SQLite 数据库 | `/var/lib/ai-invest-intraday/trading.sqlite3` |
| 在线数据库备份 | `/var/lib/ai-invest-intraday/backups/` |
| 迁移前整目录备份 | `/var/lib/ai-invest-intraday-backups/` |
| CLI 管理入口 | `/usr/local/bin/ai-invest-t` |

持仓、资金、成交、每日计划、信号及其判断依据、模型分析和复盘均以数据库为准。
`plans.json`、`state.json`、`plan-runs/*/*.jsonl` 等旧文件是迁移留档或逻辑文档路径，不能当作当前权威数据直接修改。
SQLite 使用 WAL；运行中的数据库不要只复制主文件，应使用下方在线备份命令。
每日计划由盘前分析自动生成，无手动创建、编辑、复制、发布接口。实际成交仍需如实登记，不连接券商下单。

## 配置、Nginx 和证书位置

| 用途 | 路径 / 说明 |
| --- | --- |
| Web 登录配置 | `/etc/ai-invest-web.env`：用户名、密码哈希、会话密钥 |
| 模型配置 | `/etc/ai-invest-analysis.env`：主备模型、接口地址、API Key |
| 飞书通知配置 | `/etc/ai-invest-intraday.env`：`INTRADAY_NOTIFY=feishu`、`FEISHU_WEBHOOK_URL`（机器人完整地址），启用签名校验时设置 `FEISHU_SIGN_SECRET` |
| systemd 服务和定时器 | `/etc/systemd/system/ai-invest-*.service`、`ai-invest-*.timer` |
| Nginx 主配置 | `/etc/nginx/nginx.conf` |
| 本站 Nginx 配置 | `/etc/nginx/conf.d/ai-invest-web.conf` |
| Nginx 配置模板 | `/opt/ai-invest-intraday/current/config/intraday_web_nginx.conf` |
| Nginx PID | `/run/nginx.pid` |
| TLS 证书 / 私钥 | `/etc/letsencrypt/live/ai-invest-ip/fullchain.pem`、`privkey.pem`（符号链接） |
| ACME 验证目录 | `/var/lib/letsencrypt/` |
| 自动续期脚本 | `/opt/ai-invest-intraday/current/scripts/intraday-web-tls.sh` |

## 按天服务日志

| 用途 | 路径 / 说明 |
| --- | --- |
| 业务日志目录 | `/data/log/ai-invest/`，属主 `ai-invest-monitor`，权限 0750 |
| 文件命名 | `<service>-YYYY-MM-DD.log`，按北京时间自然日切换 |
| 保留策略 | 每个服务保留最近 3 个日期文件，进程内自动清理 |
| 目录与权限配置 | `scripts/configure-service-logging.sh`、`config/systemd/ai-invest-logs.conf` |

常驻服务需重启一次以加载新的 drop-in；盘中重规划、盘前分析、盘后复盘、行情采集和巡检等
oneshot 任务在下一次启动时自动生效。

```sh
ls -lh /data/log/ai-invest
tail -f /data/log/ai-invest/web-$(TZ=Asia/Shanghai date +%F).log
cd /opt/ai-invest-intraday/current
python3 -m tools.service_logging --root /data/log/ai-invest --keep-days 3
python3 -m tools.service_logging --root /data/log/ai-invest --keep-days 3 --apply
```

Web与监控环境文件另设 `TRADING_DB_REQUIRE_EXISTING=1`，防止数据库或运行目录丢失后自动重建空账本。
三个 `.env` 均为 root 独占权限600，不在本文保存真实凭证，也不要把内容贴进日志、Git或聊天。
当前 DeepSeek 为首选，OpenAI 为备选；OpenAI 从服务器直连曾超时，不能认为备选必定可用。
模型变量：`PLAN_MODEL_BASE_URL`、`PLAN_MODEL`、`PLAN_MODEL_API_KEY`，备选为 `PLAN_FALLBACK_BASE_URL`、`PLAN_FALLBACK_MODEL`、`PLAN_FALLBACK_API_KEY`。
修改环境文件后需重启相关常驻服务；模型配置在下次分析/复盘启动时加载。
飞书迁移时，发布业务目录中的两个飞书模块，并同步更新独立巡检目录中的 `production_log_guard.py`。监控重启后读取新环境，盘前分析、盘中重规划、盘后复盘和巡检在下一次启动时读取。

Nginx 的80端口用于证书验证及跳转HTTPS，443代理到 `127.0.0.1:8766`。
修改仓库模板不会自动改变正在运行的 Nginx，必须安装到 `/etc/nginx/conf.d/` 后先检查再重载。

```sh
nginx -t
systemctl reload nginx
systemctl status nginx --no-pager
ss -lntp
```

## 服务和定时任务

| 服务 | 用途 / 执行时间（北京时间） |
| --- | --- |
| `ai-invest-web.service` | 页面、登录和私有API；常驻 |
| `ai-invest-intraday.service` | 实时行情与信号、飞书通知；常驻 |
| `ai-invest-analysis.service` / `.timer` | 08:55、09:00、09:05重试；09:10前生成当日自动计划 |
| `ai-invest-review.service` / `.timer` | 15:15、15:25、16:00收盘复盘 |
| `ai-invest-review-backup.service` / `.timer` | 16:12 共享账本备份及后续重试，详见 [复盘运维](daily-trading-analysis.md) |
| `ai-invest-web-tls.service` / `.timer` | 约每30分钟检查证书续期 |

```sh
systemctl status ai-invest-web ai-invest-intraday --no-pager
systemctl list-timers --all --no-pager
systemctl cat ai-invest-web.service
systemctl cat ai-invest-analysis.timer
# 只在改动 unit 文件后执行；修改普通 Python/JS 不需要：
systemctl daemon-reload
```

## 日志位置与排错

| 日志 | 位置 / 查看方式 |
| --- | --- |
| Web 请求与错误 | `journalctl -u ai-invest-web.service` |
| 信号监控与通知发送结果 | `journalctl -u ai-invest-intraday.service` |
| 自动计划生成及模型调用错误 | `journalctl -u ai-invest-analysis.service` |
| 收盘复盘 | `journalctl -u ai-invest-review.service` |
| 证书续期 | `journalctl -u ai-invest-web-tls.service` |
| systemd 日志存储目录 | `/var/log/journal/`（二进制格式，用journalctl读取） |
| Nginx 访问日志 | `/var/log/nginx/access.log` |
| Nginx 错误日志 | `/var/log/nginx/error.log` |
| 信号原因、分析结果、成交审计 | SQLite 数据库；登录页面查看，非普通文本日志 |

```sh
# 持续查看两个常驻服务
journalctl -u ai-invest-web -u ai-invest-intraday -f -o cat
# 当日盘前生成失败定位
journalctl -u ai-invest-analysis --since today --no-pager
# 最近100条反向代理错误
tail -n 100 /var/log/nginx/error.log
# 后端和公网健康检查
curl --fail http://127.0.0.1:8766/healthz
curl --fail https://8.133.225.219/healthz
# 查询数据库状态（不打印账户明细和密钥）
runuser -u ai-invest-monitor -- /usr/bin/python3.11 /opt/ai-invest-intraday/current/modules/etf_workspace/trading_db_admin.py status \
  --runtime /var/lib/ai-invest-intraday \
  --config /opt/ai-invest-intraday/current/modules/etf_workspace/config/intraday_513310.json
```

部署健康检查使用上面的接口和数据库状态。验证飞书时可单独发送标明用途的测试消息。真实成交登记见 `ai-invest-t buy|sell`，仅登记已经成交的事实。

成交登记支持可选的操作编号：`ai-invest-t buy 3.670 500 2026-11-12_sh513310 20261112-buy-0001`。编号需为16—80字符，重试同一笔成交时必须复用；相同编号提交不同参数会被拒绝。未提供编号的旧命令仍可执行，但会在stderr提示重复登记风险，脚本不会按价格和数量自动去重不同成交。`keep-reduction` 同样接受第二个可选参数作为操作编号。

## 如何从本机上传并部署

以下是现有服务器的增量发布流程，需在本机有 `ssh/scp` 并能登录服务器。
当前发布采用 SSH/SFTP 上传独立目录、服务账号测试、备份后原子切换；没有配置自动 CI/CD。
不要直接覆盖 `current` 内的运行代码，不上传本地 `.env`、`local/`、数据库或完整私人研究目录。
尽量在闭市且没有盘前分析、复盘任务运行时发布。

### 1. 本机验证和打包

在本地项目根目录执行，以下打包范围只包含交易工作台必需文件：

```sh
cd /Users/shimengqiang/IdeaProjects/public/ai-invest
set -eu
for suite in trading_account trading_fills intraday_server_script intraday_t_monitor intraday_web trading_workspace daily_trading trading_storage signal_quality intraday_chart_data market_context signal_alignment signal_chart_review wyckoff_signal wyckoff_methodology model_skills plan_explanations entry_risk_policy feed_freshness intraday_replan; do
  python3 -m unittest discover -s tests -p "test_${suite}.py"
done
node --check modules/etf_workspace/static/app.js
node --check modules/etf_workspace/static/landing.js
node tests/check_intraday_chart.cjs
node tests/check_intraday_research.cjs
node tests/check_market_context.cjs
node tests/check_signal_review.cjs

RELEASE_ID=$(date +%Y%m%d-%H%M%S)
STAGING_DIR=$(mktemp -d /tmp/ai-invest-release.XXXXXX)
COPYFILE_DISABLE=1 tar --exclude='__pycache__' --exclude='*.pyc' -czf "$STAGING_DIR/release.tar.gz" \
  modules/etf_workspace/static config modules/etf_workspace/model-skills \
  modules/etf_workspace/intraday_web.py modules/etf_workspace/intraday_t_monitor.py modules/etf_workspace/intraday_plan_runner.py \
  modules/etf_workspace/trading_workspace.py modules/etf_workspace/trading_account.py modules/etf_workspace/trading_fills.py modules/etf_workspace/trading_audit.py \
  modules/etf_workspace/trading_db_admin.py modules/etf_workspace/storage modules/etf_workspace/signal_research.py modules/etf_workspace/signal_diagnostics.py modules/etf_workspace/signal_chart_review.py modules/etf_workspace/market_context.py modules/etf_workspace/wyckoff_signal.py modules/etf_workspace/wyckoff_replay.py modules/etf_workspace/wyckoff_methodology.py \
  modules/etf_workspace/daily_plan_generator.py modules/etf_workspace/daily_plan_data.py modules/etf_workspace/daily_trade_review.py tools/feishu_notify.py tools/notification_config.py modules/etf_workspace/model_skills.py modules/etf_workspace/entry_risk_policy.py modules/etf_workspace/intraday_replan.py modules/etf_workspace/plan_gap_guard.py \
  tools/service_logging.py tools/ashare_history.py tools/baostock_transport.py tools/production_log_guard.py \
  scripts/intraday-t-server.sh scripts/intraday-web-tls.sh scripts/package-modules/etf_workspace/model-skills.py scripts/configure-service-logging.sh \
  modules/etf_workspace/tests/test_intraday_t_monitor.py modules/etf_workspace/tests/test_intraday_web.py modules/etf_workspace/tests/test_trading_workspace.py \
  modules/etf_workspace/tests/test_daily_trading.py modules/etf_workspace/tests/test_trading_storage.py modules/etf_workspace/tests/test_trading_account.py modules/etf_workspace/tests/test_trading_fills.py modules/etf_workspace/tests/test_intraday_server_script.py modules/etf_workspace/tests/test_signal_quality.py modules/etf_workspace/tests/test_model_skills.py modules/etf_workspace/tests/test_plan_explanations.py modules/etf_workspace/tests/test_entry_risk_policy.py modules/etf_workspace/tests/test_feed_freshness.py modules/etf_workspace/tests/test_intraday_replan.py \
  modules/etf_workspace/tests/test_intraday_chart_data.py modules/etf_workspace/tests/test_market_context.py modules/etf_workspace/tests/test_signal_alignment.py modules/etf_workspace/tests/test_signal_chart_review.py modules/etf_workspace/tests/test_wyckoff_signal.py modules/etf_workspace/tests/test_wyckoff_methodology.py tests/check_signal_review.cjs tests/fixtures/signal_20261112_135313.json tests/check_intraday_chart.cjs tests/check_intraday_research.cjs tests/check_market_context.cjs \
  tests/test_service_logging.py \
  docs/intraday-t-server.md docs/intraday-web.md docs/daily-trading-analysis.md \
  docs/trading-database.md docs/signal-methodology.md docs/wyckoff-v6-implementation.md docs/wyckoff-shared-weekly-method.md docs/server-modules/etf_workspace/model-skills.md docs/plan-execution-explanations.md docs/live-risk-confirmation.md docs/intraday-gap-replan.md
(cd "$STAGING_DIR" && shasum -a 256 release.tar.gz > SHA256SUMS)
ssh root@8.133.225.219 "mkdir -m 700 /root/ai-invest-upload-$RELEASE_ID"
scp "$STAGING_DIR/release.tar.gz" "$STAGING_DIR/SHA256SUMS" "root@8.133.225.219:/root/ai-invest-upload-$RELEASE_ID/"
printf '本次版本号：%s\n' "$RELEASE_ID"
```

验证SSH主机指纹；不关闭主机密钥检查，不把密码放进命令、脚本或仓库。
首次配置密钥登录可减少反复输入SSH密码，确认密钥可用前不要禁用原登录方式。

### 2. 服务器准备独立版本并测试

`ssh root@8.133.225.219` 登录；把版本号替换为上一步输出的实际值：

```sh
set -eu
RELEASE_ID=替换为本次版本号
UPLOAD_DIR=/root/ai-invest-upload-$RELEASE_ID
RELEASE_DIR=/opt/ai-invest-intraday/releases/$RELEASE_ID
cd "$UPLOAD_DIR"
sha256sum -c SHA256SUMS
# 禁止覆盖已存在的发布目录
mkdir "$RELEASE_DIR"
# 保留旧版本中未随本次包上传的配套文件
cp -a /opt/ai-invest-intraday/current/. "$RELEASE_DIR/"
tar -xzf release.tar.gz -C "$RELEASE_DIR"
chown -R root:ai-invest-monitor "$RELEASE_DIR"
find "$RELEASE_DIR" -type d -exec chmod 750 {} +
find "$RELEASE_DIR" -type f -exec chmod 640 {} +
cd "$RELEASE_DIR"
for suite in trading_account trading_fills intraday_server_script intraday_t_monitor intraday_web trading_workspace daily_trading trading_storage signal_quality intraday_chart_data market_context signal_alignment signal_chart_review wyckoff_signal wyckoff_methodology model_skills plan_explanations entry_risk_policy feed_freshness intraday_replan; do
  runuser -u ai-invest-monitor -- /usr/bin/python3.11 -m unittest discover -s tests -p "test_${suite}.py"
done
```

测试使用临时数据库，不操作真实账户。任何测试失败均停止发布，运行中的旧版本不受影响。

### 3. 备份、切换、验证

继续使用上一步同一个服务器 shell 中的变量：

```sh
PREVIOUS_RELEASE=$(readlink -f /opt/ai-invest-intraday/current)
printf '%s\n' "$PREVIOUS_RELEASE" > "$UPLOAD_DIR/previous-release.txt"
runuser -u ai-invest-monitor -- /usr/bin/python3.11 "$RELEASE_DIR/modules/etf_workspace/trading_db_admin.py" backup \
  --runtime /var/lib/ai-invest-intraday \
  --config "$RELEASE_DIR/modules/etf_workspace/config/intraday_513310.json" \
  --destination "/var/lib/ai-invest-intraday/backups/pre-$RELEASE_ID.sqlite3"

# 生成/复盘任务正在运行时停止本次发布，等待完成后再操作。
if systemctl is-active --quiet ai-invest-analysis || systemctl is-active --quiet ai-invest-review; then
  echo "盘前分析或复盘正在运行，停止发布" >&2
  exit 1
fi
# Nginx配置有变化时才安装，失败立即还原；验证通过前不重载。
cp -a /etc/nginx/conf.d/ai-invest-web.conf "$UPLOAD_DIR/nginx.previous.conf"
cp "$RELEASE_DIR/config/intraday_web_nginx.conf" /etc/nginx/conf.d/ai-invest-web.conf
if ! nginx -t; then
  cp "$UPLOAD_DIR/nginx.previous.conf" /etc/nginx/conf.d/ai-invest-web.conf
  exit 1
fi
systemctl stop ai-invest-web ai-invest-intraday
ln -s "$RELEASE_DIR" /opt/ai-invest-intraday/current.next
mv -Tf /opt/ai-invest-intraday/current.next /opt/ai-invest-intraday/current
systemctl start ai-invest-web ai-invest-intraday
systemctl reload nginx
# 最多给后端10秒启动时间；失败按下一节回滚。
curl --fail --retry 5 --retry-connrefused --retry-delay 2 http://127.0.0.1:8766/healthz
curl --fail https://8.133.225.219/healthz
systemctl is-active ai-invest-web ai-invest-intraday nginx
journalctl -u ai-invest-web -u ai-invest-intraday -n 30 --no-pager
```

最后用浏览器登录确认页面、计划、账户和图表正常；未登录访问 `/api/state` 应为401。
如修改systemd模板，需要另行逐个安装对应unit、`daemon-reload`并检查timer；上面命令不会自动覆盖unit和服务器密钥配置。

### 4. 回滚

仍在上述shell中、`PREVIOUS_RELEASE`正确时执行；重新登录后可从上传目录的 `previous-release.txt` 读取。

```sh
systemctl stop ai-invest-web ai-invest-intraday
ln -s "$PREVIOUS_RELEASE" /opt/ai-invest-intraday/current.rollback
mv -Tf /opt/ai-invest-intraday/current.rollback /opt/ai-invest-intraday/current
cp "$UPLOAD_DIR/nginx.previous.conf" /etc/nginx/conf.d/ai-invest-web.conf
nginx -t
systemctl start ai-invest-web ai-invest-intraday
systemctl reload nginx
curl --fail --retry 5 --retry-connrefused --retry-delay 2 https://8.133.225.219/healthz
```

回滚仅切代码和Nginx，保留最新真实成交数据。仅限数据库schema兼容的版本；有数据库迁移时必须另做迁移与回滚方案，不直接覆盖实时库。

## 安全边界

HTTPS、登录、同源与CSRF校验、请求限流、非root及文件权限已启用，详见 [Web安全说明](intraday-web.md)。
核对时业务端口仅监听本机；SSH22对公网监听，主机firewalld未启用，云安全组管理IP限制尚未核实。
尚未配置双因素认证、外部WAF和异地数据库备份。不要把公网可访问理解为数据公开，也不能保证免疫所有攻击。


## 信号同步修复（2026-11-12）

当前引擎 `wm-v5-session-aligned`，配置 `signal_engine_policy=common-closed-v1`。
新生成计划自动启用；已有当日计划用 `daily_plan_generator.upgrade_signal_engine(store)` 做有版本记录的前向迁移。
迁移保留原价格、份额、方向和原始判断，不修改有待处理T仓的计划。历史评估携带原配置，继续按原规则复盘。

- 选取ETF与全部有效权重参照实际存在的共同闭合5分钟时间戳；不补值、不使用未闭合线，共同窗口仍须在390秒内，报价仍须在120秒内。
- 境内参照的均线可衔接当日11:30→13:05正常午休；韩股连续交易不能套用午休豁免。ETF的W/M形态仍要求连续5分钟K线。
- 午休刚结束等首根闭合线、停牌复牌后K线不足，与行情真实过期分别显示。报价缺失或过期时仍禁止新增入场，价格止盈止损不依赖参照齐全。
- 卖区触及检查改为实际价格进入区间或已闭合K线价格范围与区间相交；M顶确认仍取闭合线。原先只检查最高价是否恰好落区间，会漏掉穿越及正在进入卖区的候选。
- `reference_health`、`aligned_bar_at`、`entry_checks`、`blocked_candidates` 随每轮判断保存数据库，展示具体参照、报价年龄、共同窗口和方向/价格/形态/成本拦截项。
- `blocked_candidates` 不可执行、份额为0，不算BUY_T/SELL_T，不计入真实成交胜率。原盘前仅正T限制不会自动改成双向。
- 收盘复盘新增 `signal_gate_summary`：采样价格范围、各门槛分别通过次数、方向分布及数据拦截。轮询次数不代表独立机会次数。

`tests/fixtures/signal_20261112_135313.json` 保存公开行情的精简回放样本，无账户现金和凭据，用于验证13:53反T漏判条件。
11月12日159941曾停牌至10:30；[基金管理人公告](https://static.cninfo.com.cn/finalpage/2026-11-12/1225666770.PDF)。
停牌开盘价0保留为缺失开盘价，不能丢弃整份行情，也不能把过期报价当成新鲜净值估值。


## 逐标的信号与分时复盘（版本5）

`modules/etf_workspace/signal_chart_review.py` 负责确定性核对，`daily_trade_review.py` 汇总并经存储层写入 `daily_reviews.payload_json`，不新增SQL表。
每个 `assets[]` 对应选中标的/计划，`signal_alignment` 包含：

| JSON字段 | 含义 |
| --- | --- |
| `policy` | 固定版本、5分钟分辨率、事后转折阈值和10分钟匹配窗口；不会自动调参 |
| `signals[]` | 已被通知通道接受的买卖信号，去除同类型同闭合窗口重复项；含报价时间、K线归属、价格核对、原规则复算及延迟证据 |
| `retrospective_turns[]` | 左右各2根连续K线确认的事后局部转折；不得用于回填盘中信号 |
| `retrospective_swings[]` | 相邻异向转折间波动达到0.35%且至少4个最小价位，按参考份额扣佣金与双边0.001滑点后为正的事后价差；不计入胜率 |
| `unmatched_turns[]` | 没有对应已发送信号的转折，保存窗口内最接近条件的原始采样时间和全部否决原因 |
| `summary` | 信号/转折数量、分类和逐项拦截统计；不是预测准确率 |
| `improvements[]` | 对应证据的P1/P2/P3待验证行动，`auto_apply=false` |

价格用报价时间归入实际5分钟K线区间，允许1个最小价位误差；没有对应K线或原状态时标“证据不足”，不判错。
当时规则复算只读取原采样的数据/配置/仓位，并核对当时组合风控。图形转折使用未来线，只用于收盘后诊断。
同向信号与转折以固定窗口做按时间顺序的一对一匹配：先最大化匹配数量，再最小化时间差；转折确认不跨午休、缺口和无成交K线；同日波段可持有经过正常午休。
止损、失效和时间退出单列风控退出；已有T仓的未退出原因单独检查退出政策，不误套用新增方向/资金门槛。

页面“收盘复盘”按所选标的显示5分钟收盘线、实际通知点、空心事后转折、逐点核对表、原因和改进建议。
模型输出 `model_review.assets[]`，逐标的解读，未知和重复symbol不进入结果；模型不可覆盖计算统计。
下一次盘前分析接收最近5次复盘的逐symbol核对摘要和待验证行动，结合新行情重新决策，不自动放宽风控或照搬单日最佳点。
信号模拟、前向观察和买卖点列表都以已接受通知账本为入口；仅判断成立但通知被冷却或失败的采样不冒充已发送信号。
生产记录和真实成交不回写；新通知、采样或成交会使复盘指纹变化，触发重算。

事后价差费用对照：可执行计划使用计划T份额；观望计划的100份占位配置不代表真实T规模，因此采用不超过底仓的1000份示例。该示例不产生订单、不占用资金、也不改变观望状态。

模型解读策略版本 `model_policy_version=2`：计算核对结论先展示，模型文字单列；买区、卖区覆盖依据实际命中次数，不能将局部转折未命中写成全天未触及。策略版本变更使旧模型解读重新生成，不修改原始判断。

模型复盘策略版本3：每次HTTP请求仅包含一个标的，最多并行两次，禁止跨标的复用数值。模型文本仅作定性解释，含阿拉伯数字的解读拒绝采用并回退程序结论；数值全部由确定性图表/表格展示。每标的模型来源、错误及用量分别保存，失败解读可在下次定时复盘重试。

`review_model_audit[]` 单独留存每个标的的原始模型JSON、采纳/拒绝状态及安全错误类型，便于复核错误解读；不渲染拒绝内容，也不将这些未采纳数值传给下一日分析。

周线及共享新版方法已于2026-11-12 23:20部署，184项测试和四标的真实预览通过。详见[盘前与盘中统一方法](wyckoff-shared-weekly-method.md)。预览未发布正式计划，定时任务继续08:55启动。

## 服务器模型 Skill

盘前与盘后共用 `current/modules/etf_workspace/model-skills/` 的三个固定白名单规则快照，适配器位于
`current/modules/etf_workspace/model_skills.py`。源文件、SHA256、适用范围、审计字段和更新步骤见
[服务器模型Skill接入](server-modules/etf_workspace/model-skills.md)。原文件随版本发布，业务账号只读；
没有向模型开放任意执行脚本或远程工具能力，现有环境密钥配置位置不变。

部署归档需额外包含 `modules/etf_workspace/model-skills/`、`modules/etf_workspace/model_skills.py`、
`scripts/package-modules/etf_workspace/model-skills.py`、`modules/etf_workspace/tests/test_model_skills.py`、
更新后的 `daily_plan_generator.py`、`daily_trade_review.py`、`modules/etf_workspace/static/app.js` 和说明文档。
新增校验命令：`python3 scripts/package-modules/etf_workspace/model-skills.py --check`，
测试加入 `PYTHONPATH=tools:tests python3 -m unittest test_model_skills`。

## 盘前执行摘要与约束说明

`execution-explanation-v1`记录逐份额核验原因，并以最终配置生成公开摘要；
已发布计划可基于冻结输入仅修正说明，不改变执行配置。命令与审计路径见
[执行说明修复](plan-execution-explanations.md)。新增测试 `test_plan_explanations`。

## 模型置信度与盘中确认

`wm-v7-risk-confirmation`将模型confidence改为风险提示，既有硬约束与实时量价/组合核验继续执行。
原始计划可依据冻结输入做有生效时间的版本升级，详见[盘中风险确认](live-risk-confirmation.md)。

## 开盘预热与过期行情提醒

韩股Naver返回过期报价时，也尝试Yahoo备用；仅在备用时间戳及声明延迟均通过原120秒门槛时采用。
两源均不合格时保留真实原始证据并禁止新增入场，不改写报价时刻、不延长门槛。
纳指期货原有Yahoo→新浪分钟价格采样备用路径保留。
提醒区分“行情异常”和“K线积累等待”，展示当日闭合线当前数量/4及报价年龄一位小数、120秒上限。
四根5分钟闭合线通常到09:50并等待闭合确认后才齐；停牌、数据源缺失等不能承诺届时就绪。
测试新增 `test_feed_freshness`，覆盖新鲜主源、过期切换、延迟备用拒绝、备用失败、混合提醒和纯预热不发错误通知。

## 持续生产日志巡检

独立运维服务 `ai-invest-production-guard.timer` 每60秒巡检，程序位于
`/opt/ai-invest-ops/current/production_log_guard.py`，日志与飞书告警策略、
数据库记录和停用方式见[生产巡检说明](production-log-monitor.md)。此服务不会自动重启或修改交易服务。

## 跳空后日内自动重规划

`ai-invest-intraday-replan.timer`独立生成经过校验的新版本，保留原失效门槛和旧版证据；
服务、配置、数据库字段及回滚注意事项见[重规划说明](intraday-gap-replan.md)。
发布包需包含对应 `config/systemd/ai-invest-intraday-replan.*`；安装或变更unit后运行daemon-reload。

## 按天日志启用与历史清理

代码和 `tools/service_logging.py` 发布到 `/opt/ai-invest-intraday/current` 后，以 root 执行：

```sh
# 先配置目录、权限和 drop-in，并预览将被删除的旧日期文件
ssh root@8.133.225.219 'sh -s' < scripts/configure-service-logging.sh
# 确认列表后实际清理超过 3 天的文件
ssh root@8.133.225.219 'sh -s -- --apply' < scripts/configure-service-logging.sh
# 需要让 Web/实时行情常驻服务立即写入新目录时再加 --restart
ssh root@8.133.225.219 'sh -s -- --apply --restart' < scripts/configure-service-logging.sh
```

`--vacuum-journal` 会额外执行 `journalctl --vacuum-time=3d`，只有明确需要收缩
journald 时才使用。脚本只删除 `/data/log/ai-invest` 下符合
`<service>-YYYY-MM-DD.log` 的旧文件，不删除业务数据库、运行目录或无限定日期的日志。
