#!/usr/bin/env python3
"""企业微信消息推送：让程序直接给你微信发消息。

两种模式（自动选择，配置了哪种用哪种，Webhook 优先）:

模式一：群机器人 Webhook —— 推荐，零门槛
  无需可信IP、无需可信域名、无需企业认证、无需公网服务器。
  消息发到一个企业微信内部群；开启「微信插件」后个人微信可直接收。
  频率限制 20 条/分钟，支持文本/Markdown/图片/文件/图文。

  配置（约 3 分钟）:
  1. 手机企业微信 → 「消息」页右上角「+」→ 发起群聊 → 内部群
     （群可以只有你一个人；若提示人数不足，先拉一个好友进企业通讯录）
  2. 进群 → 右上角「…」→ 消息推送（旧版叫「群机器人」）→ 添加 → 创建
  3. 复制 Webhook 地址:
     https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=693axxxx-xxxx-...
  4. .env 加一行（只填 key= 后面那串；直接贴整条 URL 也能识别）:
     WECOM_WEBHOOK_KEY=693axxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx

模式二：自建应用消息 —— 需要可信IP，个人未认证企业配置繁琐，不推荐
  需先设置可信域名（ICP备案）或公网可达的接收消息服务器，才能配可信IP。
  配置: WECOM_CORP_ID / WECOM_SECRET / WECOM_AGENT_ID
  （个人未认证企业走不通时可回退到模式一）

用法（代码中）:
  from tools.wecom_notify import send_text, send_markdown, notify_signal

  send_text("RSRS 转多信号")
  send_markdown("## 交易信号\\n> 买入 510300 @ 4.02")
  notify_signal("买入", "510300 沪深300ETF", "RSRS 突破临界值")

命令行:
  python3 tools/wecom_notify.py                     # 发送测试消息
  python3 tools/wecom_notify.py -t "纯文本内容"
  python3 tools/wecom_notify.py -m "## 标题\\n正文"
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_API_BASE = "https://qyapi.weixin.qq.com/cgi-bin"
_CN_TZ = timezone(timedelta(hours=8))


# ============================================================
# 配置加载（.env 优先，兼容环境变量，与 monitor_alert.py 同模式）
# ============================================================

def _load_config() -> dict:
    """从 .env 与 os.environ 读取企业微信配置。"""
    env_path = os.path.join(PROJECT_DIR, ".env")
    if os.path.exists(env_path):
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip().strip("\"'")
                if key not in os.environ:
                    os.environ[key] = value

    # 用户可能整条 URL 粘进来，容错提取 key
    webhook_key = os.environ.get("WECOM_WEBHOOK_KEY", "").strip()
    if "key=" in webhook_key:
        webhook_key = webhook_key.split("key=", 1)[1].split("&", 1)[0].strip()

    return {
        "webhook_key": webhook_key,
        "corp_id": os.environ.get("WECOM_CORP_ID", ""),
        "secret": os.environ.get("WECOM_SECRET", ""),
        "agent_id": os.environ.get("WECOM_AGENT_ID", ""),
        # 自建应用模式的接收人 userid；@all = 企业内所有人
        "to_user": os.environ.get("WECOM_TO_USER", "@all"),
    }


def _check_config(cfg: dict) -> None:
    """两种模式都没配置时给出明确指引。"""
    app_ready = all(cfg[k] for k in ("corp_id", "secret", "agent_id"))
    if cfg["webhook_key"] or app_ready:
        return
    raise SystemExit(
        "缺少企业微信配置（.env 中二选一）:\n"
        "  推荐  WECOM_WEBHOOK_KEY=群机器人Webhook的key   # 配置见模块 docstring\n"
        "  备选  WECOM_CORP_ID/SECRET/AGENT_ID=自建应用凭据 # 需可信IP"
    )


# ============================================================
# HTTP（仅标准库）
# ============================================================

def _get_json(url: str, params: dict) -> dict:
    url = f"{url}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post_json(url: str, payload: dict) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ============================================================
# 模式一：群机器人 Webhook
# ============================================================

def _send_webhook(cfg: dict, msgtype: str, content: str) -> dict:
    url = f"{_API_BASE}/webhook/send?key={cfg['webhook_key']}"
    resp = _post_json(url, {msgtype: {"content": content}, "msgtype": msgtype})
    if resp.get("errcode") != 0:
        raise RuntimeError(f"企业微信机器人发送失败: {resp}")
    return resp


# ============================================================
# 模式二：自建应用消息（access_token 有效期 7200s，缓存 + 提前 5 分钟刷新）
# ============================================================

_token_cache = {"token": "", "expire_at": 0.0}


def _get_access_token(cfg: dict) -> str:
    now = time.time()
    if _token_cache["token"] and now < _token_cache["expire_at"]:
        return _token_cache["token"]

    resp = _get_json(f"{_API_BASE}/gettoken", {
        "corpid": cfg["corp_id"],
        "corpsecret": cfg["secret"],
    })
    if resp.get("errcode") != 0:
        raise RuntimeError(f"获取 access_token 失败: {resp}")

    _token_cache["token"] = resp["access_token"]
    _token_cache["expire_at"] = now + resp.get("expires_in", 7200) - 300
    return _token_cache["token"]


def _send_app(cfg: dict, msgtype: str, content: str, to_user: str | None) -> dict:
    token = _get_access_token(cfg)
    payload = {
        "touser": to_user or cfg["to_user"],
        "msgtype": msgtype,
        "agentid": int(cfg["agent_id"]),
        msgtype: {"content": content},
    }
    resp = _post_json(f"{_API_BASE}/message/send?access_token={token}", payload)
    if resp.get("errcode") != 0:
        raise RuntimeError(f"企业微信发送失败: {resp}")
    return resp


# ============================================================
# 统一发送接口（Webhook 优先，自建应用兜底）
# ============================================================

def _send(cfg: dict, msgtype: str, content: str, to_user: str | None) -> dict:
    _check_config(cfg)
    if cfg["webhook_key"]:
        return _send_webhook(cfg, msgtype, content)
    return _send_app(cfg, msgtype, content, to_user)


def send_text(content: str, to_user: str | None = None) -> dict:
    """发送纯文本消息（Webhook 模式最长 2048 字节）。"""
    return _send(_load_config(), "text", content, to_user)


def send_markdown(content: str, to_user: str | None = None) -> dict:
    """发送 Markdown 消息（Webhook 模式最长 4096 字节）。

    支持 # 标题、**加粗**、> 引用、[链接](url)、
    <font color="info">绿</font>/<font color="warning">橙红</font>/
    <font color="comment">灰</font>。不支持表格和列表语法。
    """
    return _send(_load_config(), "markdown", content, to_user)


# ============================================================
# 业务封装：ai-invest 常用通知
# ============================================================

def _now() -> str:
    return datetime.now(_CN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _fmt(v) -> str:
    """float 按百分比显示，str 原样返回。"""
    return f"{v:.2%}" if isinstance(v, float) else str(v)


def notify_signal(action: str, symbol: str, reason: str = "") -> dict:
    """交易信号通知。

    示例:
      notify_signal("买入", "510300 沪深300ETF", "RSRS 转多，动量排名第一")
      notify_signal("卖出", "159920 恒生ETF", "动量跌破阈值")
    """
    emoji = {"买入": "🔴", "卖出": "🟢"}.get(action, "⚪")
    lines = [
        f"## {emoji} 交易信号",
        f"**操作**: {action}",
        f"**标的**: {symbol}",
        f"**时间**: {_now()}",
    ]
    if reason:
        lines += ["", f"> {reason}"]
    return send_markdown("\n".join(lines))


def notify_backtest(strategy: str, annual_return, max_drawdown, sharpe) -> dict:
    """回测完成通知。收益/回撤传小数（0.23 → 23.00%）或字符串均可。"""
    content = "\n".join([
        "## 📊 回测完成",
        f"**策略**: {strategy}",
        f"**年化收益**: {_fmt(annual_return)}",
        f"**最大回撤**: {_fmt(max_drawdown)}",
        f"**夏普比率**: {sharpe}",
        f"**时间**: {_now()}",
    ])
    return send_markdown(content)


def notify_momentum_scan(ranking: list[tuple[str, str]], top_n: int = 3) -> dict:
    """动量扫描结果通知。ranking 为 [(代码, 名称), ...] 按动量降序。"""
    lines = [f"## 🔭 动量扫描 Top{min(top_n, len(ranking))}", f"**时间**: {_now()}", ""]
    for i, (code, name) in enumerate(ranking[:top_n], 1):
        lines.append(f"{i}. **{name}** ({code})")
    return send_markdown("\n".join(lines))


# ============================================================
# 命令行入口
# ============================================================

def _main() -> None:
    parser = argparse.ArgumentParser(description="企业微信消息推送")
    parser.add_argument("-t", "--text", help="发送纯文本内容")
    parser.add_argument("-m", "--markdown", help="发送 Markdown 内容（\\n 表示换行）")
    args = parser.parse_args()

    if args.text:
        send_text(args.text)
        print("✅ 文本消息已发送")
    elif args.markdown:
        send_markdown(args.markdown.replace("\\n", "\n"))
        print("✅ Markdown 消息已发送")
    else:
        send_text("✅ 企业微信推送配置成功！这条消息来自 ai-invest 程序。")
        send_markdown(
            "## 🎉 Markdown 消息测试\n"
            "> 支持标题、**加粗**、引用格式\n\n"
            "可用于推送：\n"
            "1. 交易信号\n"
            "2. 回测结果\n"
            "3. 动量扫描 / RSRS 状态"
        )
        print("✅ 两条测试消息已发送，请查看企业微信或微信")


if __name__ == "__main__":
    _main()
