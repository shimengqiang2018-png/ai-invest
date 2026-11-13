#!/usr/bin/env python3
"""同花顺 Mac 本地桥 — 命令行单次查询。

用法:
    python3 -m ths_bridge.cli health
    python3 -m ths_bridge.cli positions
    python3 -m ths_bridge.cli assets
    python3 -m ths_bridge.cli all        # 健康 + 持仓 + 资金 一次输出
    python3 -m ths_bridge.cli dump --out /tmp/ths_ax_dump.txt
"""

from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from .driver import DriverError, health, read_assets_raw, read_positions_raw
from .parser import parse_assets, parse_positions


def _print(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="同花顺 Mac 本地桥 CLI")
    parser.add_argument("command", choices=["health", "positions", "assets", "all", "dump", "version"])
    parser.add_argument("--out", default=None, help="dump 输出文件路径")
    args = parser.parse_args()

    if args.command == "version":
        print(f"ths-bridge {__version__}")
        return

    try:
        if args.command == "health":
            _print(health())
        elif args.command == "positions":
            _print(parse_positions(read_positions_raw()))
        elif args.command == "assets":
            _print(parse_assets(read_assets_raw()))
        elif args.command == "all":
            _print(
                {
                    "health": health(),
                    "positions": parse_positions(read_positions_raw()),
                    "assets": parse_assets(read_assets_raw()),
                }
            )
        elif args.command == "dump":
            from .dump_ax import dump_tree

            path = dump_tree(args.out)
            print(f"AX 树已导出: {path}")
    except DriverError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
