"""Bound BaoStock's socket reads, including its unhandled EOF case."""

import time


class BoundedSocket:
    """给 BaoStock 的 socket 包一层总超时和「EOF 视为错误」的保护。

    BaoStock 的 recv 循环在服务端不返回终止符时会无限等待；``send`` 时重置
    总期限，``recv`` 用剩余时间设置单次 timeout，空结果直接抛 ConnectionError。
    """
    def __init__(self, sock, seconds=45, clock=time.monotonic, before_send=None):
        self.sock = sock
        self.seconds = seconds
        self.clock = clock
        self.deadline = clock() + seconds
        self.before_send = before_send

    def send(self, value):
        if self.before_send is not None:
            self.before_send()
        self.deadline = self.clock() + self.seconds
        self.sock.settimeout(self.seconds)
        self.sock.sendall(value)
        return len(value)

    def recv(self, size):
        remaining = self.deadline - self.clock()
        if remaining <= 0:
            raise TimeoutError("BaoStock response exceeded request deadline")
        self.sock.settimeout(remaining)
        result = self.sock.recv(size)
        if not result:
            raise ConnectionError("BaoStock closed the connection before response terminator")
        return result

    def __getattr__(self, name):
        return getattr(self.sock, name)


def install(seconds=45, before_send=None):
    """Apply before login; the wrapper affects only BaoStock-owned sockets.

    ``before_send`` 可用于每次请求前做磁盘剩余空间等前置检查（见 main）。
    该 monkey patch 只替换 BaoStock 的连接函数，不影响进程内其他 socket。
    """
    import baostock.common.context as context
    import baostock.common.contants as constants
    import baostock.util.socketutil as transport
    import socket

    if before_send is None:
        before_send = getattr(transport, "_ai_invest_before_send", None)
    else:
        transport._ai_invest_before_send = before_send

    def connect(self, api_key):
        previous = getattr(context, "default_socket", None)
        if previous is not None:
            previous.close()
        context.default_socket = None
        host = (constants.BAOSTOCK_VIP_SERVER_IP if api_key.startswith("bs-")
                else constants.BAOSTOCK_SERVER_IP)
        connection = socket.create_connection((host, constants.BAOSTOCK_SERVER_PORT), timeout=seconds)
        context.default_socket = BoundedSocket(connection, seconds, before_send=before_send)

    transport.SocketUtil.connect = connect


def main():
    import argparse
    import os
    from pathlib import Path
    import shutil
    import sys
    import time

    try:
        from tools import service_logging
    except ImportError:
        import service_logging

    log = service_logging.setup("market-history", console=False)
    started = time.monotonic()
    log.info("start argv=%s", service_logging.redact(" ".join(sys.argv[1:]), 300))
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--root", default="data/market-history")
    args, _ = parser.parse_known_args()
    minimum = float(os.getenv("AI_INVEST_HISTORY_MIN_FREE_GB", "5")) * 1024 ** 3

    from tools.baostock_access import RequestBudget, collector_lease, CollectorBusy
    budget = RequestBudget(args.root, log=log.info)

    def disk_guard():
        root = Path(args.root).resolve()
        while not root.exists():
            root = root.parent
        if shutil.disk_usage(root).free < minimum:
            raise SystemExit("Market history stopped: free space below configured reserve")
        budget.before_send()

    install(before_send=disk_guard)
    try:
        from tools.ashare_history import main as collect_main
        if 'status' in sys.argv[1:]:
            code = collect_main()
        else:
            try:
                with collector_lease(args.root):
                    code = collect_main()
            except CollectorBusy as exc:
                log.info('[request budget] skipped: %s', exc)
                code = 0
    except BaseException as exc:
        log.exception("failed error=%s elapsed=%.2fs",
                      service_logging.exception_text(exc), time.monotonic() - started)
        raise
    log.info("exit code=%s elapsed=%.2fs", code, time.monotonic() - started)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
