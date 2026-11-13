#!/usr/bin/env python3
"""同花顺 Mac 本地桥 — 本地 REST 服务。

用法:
    python3 -m ths_bridge.server
    python3 -m ths_bridge.server --port 17180 --host 127.0.0.1

端点（需携带 X-Ths-Bridge-Token 请求头）:
    GET  /api/v2/health              客户端运行状态
    GET  /api/v2/account/positions   持仓列表（支持 ?refresh=1 强制刷新）
    GET  /api/v2/account/assets      资金摘要
    GET  /openapi.json               接口说明
    GET  /docs                       简单文档页
"""

from __future__ import annotations

import argparse
import json
import logging
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__, config
from .driver import DriverError, health, read_assets_raw, read_positions_raw
from .parser import parse_assets, parse_positions

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ths-bridge")


class _Cache:
    """短 TTL 内存缓存，避免反复点击同花顺 UI。"""

    def __init__(self, ttl: float = 5.0):
        self.ttl = ttl
        self._lock = threading.Lock()
        self._data: dict[str, tuple[float, dict]] = {}

    def get(self, key: str) -> dict | None:
        with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            ts, value = item
            if time.monotonic() - ts > self.ttl:
                return None
            return value

    def set(self, key: str, value: dict) -> None:
        with self._lock:
            self._data[key] = (time.monotonic(), value)


cache = _Cache(ttl=5.0)


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = f"ThsBridge/{__version__}"

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    def _json(self, obj: dict, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, code: str, message: str, status: int = 400) -> None:
        self._json({"ok": False, "error": {"code": code, "message": message}}, status=status)

    def _authorized(self) -> bool:
        token = config.get_token()
        if not token:
            return False
        header = self.headers.get("X-Ths-Bridge-Token", "")
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            header = auth[7:]
        parsed = urlparse(self.path)
        query_token = parse_qs(parsed.query).get("token", [""])[0]
        candidate = header or query_token
        return bool(candidate) and secrets.compare_digest(candidate, token)

    # ------------------------------------------------------------------
    # 路由
    # ------------------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/":
            return self._json(self._service_info())
        if path == "/docs":
            return self._docs_page()
        if path == "/openapi.json":
            return self._json(self._openapi())
        if not path.startswith("/api/v2"):
            return self._error("not_found", f"未知路径: {path}", 404)
        if not self._authorized():
            return self._error("unauthorized", "缺少或错误的 X-Ths-Bridge-Token", 401)
        if path == "/api/v2/health":
            return self._json(self._health())
        if path == "/api/v2/account/positions":
            return self._json(self._positions(refresh=False))
        if path == "/api/v2/account/assets":
            return self._json(self._assets(refresh=False))
        return self._error("not_found", f"未知路径: {path}", 404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        if not path.startswith("/api/v2"):
            return self._error("not_found", f"未知路径: {path}", 404)
        if not self._authorized():
            return self._error("unauthorized", "缺少或错误的 X-Ths-Bridge-Token", 401)
        if path == "/api/v2/refresh":
            return self._json(
                {
                    "ok": True,
                    "positions": self._positions(refresh=True),
                    "assets": self._assets(refresh=True),
                }
            )
        return self._error("not_found", f"未知路径: {path}", 404)

    def log_message(self, fmt: str, *args) -> None:  # 静默默认访问日志
        log.info("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------------
    # 实现
    # ------------------------------------------------------------------
    @staticmethod
    def _service_info() -> dict:
        return {
            "name": "ths-bridge",
            "version": __version__,
            "reference": "tonghuasun-agent 本机服务形态（REST /api/v2 + 令牌）",
            "endpoints": [
                "/api/v2/health",
                "/api/v2/account/positions",
                "/api/v2/account/assets",
                "/api/v2/refresh",
                "/openapi.json",
                "/docs",
            ],
            "auth": "X-Ths-Bridge-Token",
        }

    @staticmethod
    def _openapi() -> dict:
        return {
            "openapi": "3.0.0",
            "info": {"title": "同花顺 Mac 本地桥", "version": __version__},
            "paths": {
                "/api/v2/health": {"get": {"summary": "客户端运行状态"}},
                "/api/v2/account/positions": {"get": {"summary": "持仓列表"}},
                "/api/v2/account/assets": {"get": {"summary": "资金摘要"}},
                "/api/v2/refresh": {"post": {"summary": "强制刷新持仓与资金"}},
            },
        }

    @staticmethod
    def _safe(fn, key: str, refresh: bool, kind: str) -> dict:
        if not refresh:
            cached = cache.get(key)
            if cached is not None:
                cached["cached"] = True
                return cached
        try:
            result = fn()
        except DriverError as exc:
            return {"ok": False, "kind": kind, "error": {"code": "driver_error", "message": str(exc)}}
        result["cached"] = False
        cache.set(key, result)
        return result

    def _health(self) -> dict:
        try:
            h = health()
        except DriverError as exc:
            return {"ok": False, "error": {"code": "driver_error", "message": str(exc)}}
        return {"ok": True, **h}

    def _positions(self, refresh: bool) -> dict:
        return self._safe(
            lambda: parse_positions(read_positions_raw()),
            key="positions",
            refresh=refresh,
            kind="positions",
        )

    def _assets(self, refresh: bool) -> dict:
        return self._safe(
            lambda: parse_assets(read_assets_raw()),
            key="assets",
            refresh=refresh,
            kind="assets",
        )

    def _docs_page(self) -> None:
        html = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>同花顺 Mac 本地桥</title></head>
<body style="font-family:-apple-system,sans-serif;max-width:760px;margin:40px auto">
<h1>同花顺 Mac 本地桥 v{__version__}</h1>
<p>参考 <b>tonghuasun-agent</b> 的本机服务形态：只监听 127.0.0.1，所有 /api/v2 请求
需携带 <code>X-Ths-Bridge-Token</code> 请求头。</p>
<ul>
<li><code>GET /api/v2/health</code> — 客户端运行状态</li>
<li><code>GET /api/v2/account/positions</code> — 持仓列表（?refresh=1 强制刷新）</li>
<li><code>GET /api/v2/account/assets</code> — 资金摘要</li>
<li><code>POST /api/v2/refresh</code> — 强制刷新</li>
<li><code>GET /openapi.json</code> — 接口说明</li>
</ul>
<p>示例：<code>curl -H "X-Ths-Bridge-Token: $TOKEN" http://127.0.0.1:{config.get_port()}/api/v2/account/positions</code></p>
</body></html>"""
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    parser = argparse.ArgumentParser(description="同花顺 Mac 本地桥")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=None, help=f"监听端口（默认 {config.DEFAULT_PORT}）")
    parser.add_argument("--show-token", action="store_true", help="显示访问令牌")
    parser.add_argument("--check", action="store_true", help="仅检查客户端是否运行后退出")
    args = parser.parse_args()

    cfg = config.ensure_config(port=args.port)
    port = cfg["port"]
    if args.show_token:
        print(f"access_token={cfg['access_token']}")
        print(f"config={config.config_path()}")
        return
    if args.check:
        h = health()
        print(json.dumps(h, ensure_ascii=False, indent=2))
        return

    httpd = ThreadingHTTPServer((args.host, port), BridgeHandler)
    log.info(
        "同花顺本地桥已启动: http://%s:%s  token=%s…  config=%s",
        args.host,
        port,
        cfg["access_token"][:8],
        config.config_path(),
    )
    log.info("请求需携带请求头 X-Ths-Bridge-Token: %s", cfg["access_token"])
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("已退出")


if __name__ == "__main__":
    main()
