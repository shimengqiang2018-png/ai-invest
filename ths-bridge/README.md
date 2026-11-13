# 同花顺 Mac 本地桥（ths-bridge）

参考 [zhuyifang/tonghuasun-agent](https://github.com/zhuyifang/tonghuasun-agent)
实现的 **macOS 原生版**：本地代码直接驱动 Mac 版同花顺客户端，读取**已登录
用户的持仓和资金数据**，以带令牌的本地 REST 服务对外提供。

## 为什么不能直接安装原项目

原项目的核心机制是 Windows 专属：

1. 它要求安装**同花顺远航版**（`happ.exe` / `Hevo.App`），只有 Windows 版本；
2. 插件本体是闭源 C#/.NET DLL，被加载进远航版进程的 `PluginSdks` 目录；
3. 安装/配置依赖 PowerShell、netsh URL ACL、`%LOCALAPPDATA%` 等 Windows 能力。

Mac 上官方只有 App Store 版同花顺（`cn.com.10jqka.macstockPro`），没有上述
插件加载机制，因此原项目无法在 Mac 上安装运行。

## Mac 方案可行性

- 本机已安装**同花顺 5.3.3**（App Store 版，纯原生 AppKit 应用，无内嵌网页引擎），
  支持券商在线交易，登录后可查看持仓；
- 开源项目 [zetatez/evolving](https://github.com/zetatez/evolving) 已证明
  通过 AppleScript / 辅助功能（Accessibility）读取 Mac 同花顺持仓、委托、
  资金表格的路径可行；
- 本项目沿用该思路，改用 JXA（JavaScript for Automation）以便直接输出 JSON，
  并保持与参考项目一致的本地服务形态（`127.0.0.1` + 随机访问令牌 +
  `/api/v2` REST）。

## 架构

```text
同花顺 Mac 客户端（已登录券商账户）
        │  AppleScript / JXA（辅助功能）
        ▼
ths_bridge.driver  ──►  读取持仓表 / 资金摘要
        │
        ▼
ths_bridge.parser  ──►  表头映射 → 结构化 JSON
        │
        ▼
本地 REST 服务  127.0.0.1:17180  （X-Ths-Bridge-Token 鉴权）
        │
        ├─ /api/v2/health
        ├─ /api/v2/account/positions
        ├─ /api/v2/account/assets
        └─ /api/v2/refresh
```

## 目录

```text
ths-bridge/
  ths_bridge/
    driver.py     JXA 脚本 + osascript 执行（导航、读表、读资金）
    parser.py     持仓 / 资金解析（表头驱动 + 兜底列顺序）
    server.py     本地 REST 服务（stdlib http.server，无第三方依赖）
    cli.py        命令行单次查询
    dump_ax.py    导出客户端 AX 树（校准选择器用）
    config.py     令牌与配置（~/Library/Application Support/ThsBridge）
  tests/
    test_parser.py
```

## 首次使用

### 1. 权限

打开 系统设置 → 隐私与安全性：

- **辅助功能**：勾选运行本桥的终端（Terminal / iTerm / IDE 等）；如果直接
  用 Python 跑，把 `python3`（或对应解释器）也加进去；
- **自动化**：首次运行时允许 `osascript` 控制「系统事件」和「同花顺」。

### 2. 登录同花顺并进入交易界面

打开同花顺，登录**同花顺账号**并**登录券商账户**（委托/交易页），进入
交易界面后能看到「持仓」页即可。本桥只读取数据，不执行任何交易操作。

### 3. 冒烟测试（CLI）

```bash
cd ths-bridge
python3 -m ths_bridge.cli health        # 客户端是否在运行
python3 -m ths_bridge.cli positions     # 读取并解析持仓
python3 -m ths_bridge.cli assets        # 读取并解析资金摘要
```

持仓输出示例：

```json
{
  "ok": true,
  "position_count": 2,
  "positions": [
    {
      "code": "518880",
      "name": "黄金ETF",
      "quantity": "10000",
      "available": "10000",
      "cost_price": "7.850",
      "current_price": "9.530",
      "market_value": "95300.00",
      "float_pnl": "16800.00",
      "pnl_ratio": "21.40%",
      "_parsed": { "quantity": 10000.0, "current_price": 9.53 }
    }
  ],
  "snapshot_time": "2026-08-25T17:58:00+08:00"
}
```

### 4. 启动 REST 服务

```bash
python3 -m ths_bridge.server                 # 默认 127.0.0.1:17180
python3 -m ths_bridge.server --show-token    # 查看访问令牌
```

首次运行会自动生成随机令牌并保存在
`~/Library/Application Support/ThsBridge/config.json`（权限 0600）。
可用 `THS_BRIDGE_HOME` 环境变量覆盖目录。

```bash
TOKEN=$(python3 -c "import json,pathlib;print(json.loads(pathlib.Path.home().joinpath('Library/Application Support/ThsBridge/config.json').read_text())['access_token'])")

curl -H "X-Ths-Bridge-Token: $TOKEN" http://127.0.0.1:17180/api/v2/health
curl -H "X-Ths-Bridge-Token: $TOKEN" http://127.0.0.1:17180/api/v2/account/positions
curl -H "X-Ths-Bridge-Token: $TOKEN" http://127.0.0.1:17180/api/v2/account/assets
curl -X POST -H "X-Ths-Bridge-Token: $TOKEN" http://127.0.0.1:17180/api/v2/refresh
```

默认结果有 5 秒缓存，避免每次请求都切换同花顺界面；需要强制刷新时加
`?refresh=1` 或调用 `/api/v2/refresh`。

## 界面变化时如何校准

同花顺客户端升级可能改变按钮顺序、滚动区序号或表头。遇到读不到数据时：

```bash
python3 -m ths_bridge.cli dump --out /tmp/ths_ax_dump.txt
```

把导出文件发给我（或自己查看），重点核对：

- 「交易」按钮的名称或索引（`driver.py` 中 `TRADE_BUTTON_FALLBACK_INDEX`，
  默认 5，即第 6 个按钮）；
- 持仓表所在的滚动区序号（`scroll_area`）；
- 表头按钮组（`group 1 of table`）的标题是否仍是 证券代码 / 证券名称 / 股票余额 …
- 资金摘要是否仍在窗口静态文本里。

## 已知限制

- **只读**：本桥只查询持仓和资金，不含登录、下单、撤单等操作；
- 依赖客户端 UI 结构：客户端升级后可能需要重新校准（用上面的 dump 工具）；
- 依赖辅助功能权限：无 GUI 会话（例如 ssh 纯命令行、后台守护进程）下无法
  驱动客户端，需要在用户登录的图形会话中运行；
- 读取时会短暂把同花顺切到交易页（这是读取表格的必要操作，已用缓存降低频率）。

## 后续可做

- 把持仓快照写入 MySQL（对齐项目现有 `db.py` 数据访问层），供调度通知使用；
- 增加「委托 / 成交」查询（沿用 evolving 的导航路径扩展）；
- 增加可配置的自动登录（需要处理券商验证码，风险自负，默认不做）。
