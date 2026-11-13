"""本地桥配置与访问令牌管理。

参考 tonghuasun-agent 的设计：配置与随机访问令牌保存在用户目录
（macOS 为 ~/Library/Application Support/ThsBridge），服务只监听
127.0.0.1，请求必须携带访问令牌。
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path

APP_NAME = "ThsBridge"
DEFAULT_PORT = 17180


def home_dir() -> Path:
    override = os.environ.get("THS_BRIDGE_HOME", "").strip()
    if override:
        p = Path(override).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path.home() / ".config"
    d = base / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def config_path() -> Path:
    return home_dir() / "config.json"


def load_config() -> dict:
    p = config_path()
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {}


def ensure_config(port: int | None = None) -> dict:
    """读取配置；首次运行生成随机访问令牌并落盘。"""
    cfg = load_config()
    changed = False
    if not cfg.get("access_token"):
        cfg["access_token"] = secrets.token_hex(32)
        changed = True
    if port is not None and cfg.get("port") != port:
        cfg["port"] = port
        changed = True
    if not cfg.get("port"):
        cfg["port"] = DEFAULT_PORT
        changed = True
    if changed:
        p = config_path()
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    return cfg


def get_token() -> str:
    return ensure_config().get("access_token", "")


def get_port() -> int:
    return int(ensure_config().get("port") or DEFAULT_PORT)
