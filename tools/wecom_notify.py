#!/usr/bin/env python3
"""旧企业微信配置及通知入口。公开的发送函数现使用飞书。

公开的发送函数读取 FEISHU_WEBHOOK_URL，兼容旧模块名和函数名。
显式调用分发器的 wecom 通道时，使用 WECOM_WEBHOOK_KEY 或
WECOM_CORP_ID / WECOM_SECRET / WECOM_AGENT_ID。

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
    try:
        from tools.notification_config import load_environment
    except ModuleNotFoundError:
        from notification_config import load_environment
    env = load_environment()

    # 用户可能整条 URL 粘进来，容错提取 key
    webhook_key = env.get("WECOM_WEBHOOK_KEY", "").strip()
    if "key=" in webhook_key:
        webhook_key = webhook_key.split("key=", 1)[1].split("&", 1)[0].strip()

    return {
        "webhook_key": webhook_key,
        "corp_id": env.get("WECOM_CORP_ID", ""),
        "secret": env.get("WECOM_SECRET", ""),
        "agent_id": env.get("WECOM_AGENT_ID", ""),
        # 自建应用模式的接收人 userid；@all = 企业内所有人
        "to_user": env.get("WECOM_TO_USER", "@all"),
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
    """通过兼容入口向飞书发送纯文本。"""
    try:
        from tools.notification_dispatch import send_text as dispatch
    except ModuleNotFoundError:
        from notification_dispatch import send_text as dispatch
    return dispatch(content, to_user)


def send_markdown(content: str, to_user: str | None = None) -> dict:
    """通过兼容入口向飞书发送 Markdown 卡片。"""
    try:
        from tools.notification_dispatch import send_markdown as dispatch
    except ModuleNotFoundError:
        from notification_dispatch import send_markdown as dispatch
    return dispatch(content, to_user)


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
    parser = argparse.ArgumentParser(description="飞书消息推送（兼容旧命令）")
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
        send_text("✅ 飞书推送配置成功！这条消息来自 ai-invest 程序。")
        send_markdown(
            "## 🎉 Markdown 消息测试\n"
            "> 支持标题、**加粗**、引用格式\n\n"
            "可用于推送：\n"
            "1. 交易信号\n"
            "2. 回测结果\n"
            "3. 动量扫描 / RSRS 状态"
        )
        print("✅ 两条测试消息已发送，请查看飞书群")


if __name__ == "__main__":
    _main()
