> 历史文档 · 2026-12-26 已下线 ETF 交易台。本页的盘前计划、盘中监控、复盘、成交登记、模型规则和旧存储说明已停用。现行功能见[模块结构](module-structure.md)。

# AI Invest 每日交易工作台

前端：`modules/etf_workspace/static/`，无构建依赖、无外部CDN。
后端：`modules/etf_workspace/intraday_web.py`，仅Python标准库，监听`127.0.0.1:8766`。
服务器由Nginx代理，入口`https://8.133.225.219/`。公网HTTPS、登录、私有数据及静态资源已验证。
云安全组需保持TCP 80/443放行，80用于证书验证及HTTPS跳转。

每日计划现由盘前任务自动生成，不再提供手动创建、编辑、复制或发布接口。自动分析、账户投影、实时判断审计与收盘复盘的完整说明见 [daily-trading-analysis.md](daily-trading-analysis.md)。

## 功能与数据

- 页面每3秒读取服务器状态；开市行情采集每30秒一次，休市每5分钟一次。
- 独立落地页 `/`、用户名登录、工作台 `/workspace`。默认用户名 `admin`，原访问密码继续使用。
- 按日期查看多个ETF自动计划；持仓校准及实际成交登记保留，计划仅由盘前分析任务生成。
- 展示所选ETF五分钟K线、MA3及买卖观察区；参照标的及权重按计划配置。
- 只有当日已发布计划产生新入场提醒；旧计划未平T仓继续监控退出。草稿不会触发提醒。
- 各计划的信号、成交和净额隔离；已有513310账本保留。
- 信号以监控进程实际输出为准，页面采集器只读行情、不生成独立交易建议。
- 显示每个源的报价时间，休市/过期数据与当前信号明确区分。
- 查看信号审计、登记历史、已登记T仓和已完成回转净额。
- 登记真实买入/卖出及确认反T转减仓；不连接券商、不发送证券委托。
- 使用相同runtime的排他锁、原子状态更新和请求幂等编号防止并发重记。
- 成交history与持仓通过SQLite事务原子保存；CLI与页面共用账本。

## 访问配置

`/etc/ai-invest-web.env`保存登录用户名（`INTRADAY_WEB_USERNAME`）、PBKDF2访问密码哈希、随机会话密钥，不保存明文登录密码。
独立于SSH密码和飞书密钥。服务账号为`ai-invest-monitor`。
部署时的一次性交付密码只保存在本地已忽略的`local/intraday-web-access.txt`，请妥善保存。

会话Cookie为HttpOnly、Secure、SameSite=Strict；写入需要CSRF令牌和同源检查。
登录限制5分钟5次，退出后旧会话撤销。未登录无法读取行情、策略或成交API。

```sh
systemctl status ai-invest-web.service
journalctl -u ai-invest-web.service -f
systemctl restart ai-invest-web.service
```

## IP证书

使用Let's Encrypt短期IP证书，Certbot >=5.4。Nginx的HTTP入口仅用于ACME验证，
获得证书后HTTP跳转HTTPS。配置模板：`config/intraday_web_nginx.conf`。
`scripts/intraday-web-tls.sh`负责首次签发、续期和Nginx重载，已安装为服务器定时服务，每30分钟检查。
安全组未放行时，页面服务可在服务器内部验证，但不能声称公网已上线。

## 验证

```sh
python3 -m unittest discover -s tests -p 'test_intraday_t_monitor.py'
python3 -m unittest discover -s tests -p 'test_intraday_web.py'
python3 -m unittest discover -s tests -p 'test_trading_workspace.py'
node --check modules/etf_workspace/static/app.js
node --check modules/etf_workspace/static/landing.js
```

覆盖登录、私有API、CSRF、并发重试幂等、佣金/账本一致性、退出撤销和安全Cookie。
前端为真实交易工作台，未采用营销页的全屏hero和滚动特效。
设计技能自动门禁未激活（GATE: OFF）；本地Chrome启动受限，截图检查未完成。


## 公网安全边界（2026-11-11）

- HTTPS 入口由 Nginx 代理，业务进程仅监听 127.0.0.1:8766。80 跳转固定 IP 的 HTTPS，避免 Host 注入跳转。
- 未登录不能访问账户、计划、行情判断和审计 API。静态文件采用白名单，数据库、配置、密钥不能通过静态路径下载。
- 密码采用 PBKDF2 哈希；HMAC 签名会话有效期12小时，Cookie 使用 Secure/HttpOnly/SameSite=Strict。修改密码哈希后旧会话失效；退出撤销记录写入数据库，重启也不能恢复旧会话。
- 写操作强制同源 Origin、Host 白名单和 CSRF token，跨站 Sec-Fetch-Site 被拒绝；仅接受限长 JSON。已移除 POST /api/plans 和 PlanStore.save。
- 登录限制5分钟5次；Nginx另设登录、普通请求及连接限制。业务最多32个并发处理线程，套接字10秒超时。
- 非 root 服务用户，NoNewPrivileges、ProtectSystem=strict，仅运行目录可写。数据库和密钥配置权限600；代码不包含生产凭证。
- 以上不能保证免受所有攻击或流量耗尽。SSH 22仍对公网监听；云安全组是否限定管理IP需要另外核对。尚未配置双因素认证、外部WAF或异地备份。不要在没有验证密钥登录与恢复路径前关闭现有SSH登录方式。

复核依据：[OWASP 会话管理](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html)、[OWASP CSRF防护](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)。

服务器目录、Nginx、日志与上传发布/回滚命令统一见 [服务器运维与部署](intraday-t-server.md)。

## 客户端断开与判断记录接口（2026-11-12）

响应发送时遇到BrokenPipe、连接重置或超时，结束该连接，不把客户端断开误报为数据库故障，也不向断开的连接再发送503。`/api/evaluations` 默认返回最近100轮的摘要（状态、原因、评分、时效和参照贡献），完整配置与行情原始证据继续保存在数据库。数据库层按索引顺序执行SQL LIMIT，避免每次拉取全部日内记录。Nginx响应缓冲为8×64KB，减少正常工作台响应落临时文件。


账户核对弹窗采用独立最大960px宽度与视口高度限制，标题和确认区固定在内容滚动区之外；小屏表格独立横向滚动并显示提示。布局验证覆盖1440×900、1024×768、768×1024、390×844、320×640及844×390，以及20行持仓。验证使用本地隔离账户，未提交生产账户校准。

### 午休时间轴（2026-11-12）

K线、联动比较和复盘走势采用240分钟交易时间轴，11:30与13:00共用一个节点，正常午休接至下午首个真实数据点（五分钟线通常为13:05）。异常交易时段缺口、跨日仍断线；不生成13:00的虚构K线。联动图折叠中国午休区间，外盘在此区间的原始行情仍保存，展示时略去。此项只调整图表，不改变信号计算中的连续性和数据时效规则。
