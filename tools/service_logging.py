"""Daily file logging shared by all AI Invest services.

Layout::

    /data/log/ai-invest/overnight-2026-11-22.log
    /data/log/ai-invest/web-2026-11-22.log
    /data/log/ai-invest/market-history-2026-11-22.log

Rules:

* one file per Beijing calendar day (Asia/Shanghai), not UTC;
* only the newest three daily files are kept (today + previous two days);
* the directory is created on demand and can be overridden with
  ``AI_INVEST_LOG_ROOT``;
* if the directory cannot be created or written (local macOS checkout,
  systemd sandbox without ``ReadWritePaths``), logging falls back to stderr so
  a logging failure never stops a trading-related job;
* every message passes through :func:`redact`, masking webhook URLs, API keys
  and ``password=`` style values before they reach the file.

The same module can be executed to inspect or prune existing logs::

    python3 -m tools.service_logging --root /data/log/ai-invest --keep-days 3
    python3 -m tools.service_logging --root /data/log/ai-invest --keep-days 3 --apply
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

CN = ZoneInfo("Asia/Shanghai")
DEFAULT_LOG_ROOT = Path("/data/log/ai-invest")
DEFAULT_KEEP_DAYS = 3
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s [%(process)d] %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_WEBHOOK_RE = re.compile(r"https?://(?:open\.feishu\.cn|open\.larksuite\.com|qyapi\.weixin\.qq\.com)/[^\s\"']+")
_API_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")
_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_-]?key)\b(\s*[=:]\s*)[^\s,;\"']+")

_configured: set = set()
_lock = threading.Lock()


def log_root() -> Path:
    """Resolved log directory; ``AI_INVEST_LOG_ROOT`` wins over the default."""
    return Path(os.getenv("AI_INVEST_LOG_ROOT", str(DEFAULT_LOG_ROOT))).expanduser()


def today() -> str:
    """Beijing calendar date used in file names (not the host's UTC date)."""
    return datetime.now(CN).strftime("%Y-%m-%d")


def redact(text: object, limit: int = 500) -> str:
    """Mask secrets and truncate a message before writing it to disk."""
    value = str(text)
    value = _WEBHOOK_RE.sub("[webhook已隐藏]", value)
    value = _API_KEY_RE.sub("[密钥已隐藏]", value)
    value = _SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + "***", value)
    if limit and len(value) > limit:
        value = value[:limit] + "…"
    return value


def exception_text(exc: BaseException, limit: int = 300) -> str:
    """One-line exception text safe for logs: type + redacted message."""
    return redact("%s: %s" % (type(exc).__name__, exc), limit)


class DailyFileHandler(logging.Handler):
    """Append to ``<service>-YYYY-MM-DD.log`` and prune older daily files.

    Rotation is checked on every record instead of relying on a timer, so a
    process that stays alive across midnight switches files on its next log
    line. Only date-stamped files belonging to the same service are pruned;
    unrelated files in the directory are never touched.
    """

    def __init__(self, directory: Path, service: str, keep_days: int = DEFAULT_KEEP_DAYS):
        super().__init__()
        self.directory = Path(directory)
        self.service = service
        self.keep_days = max(1, int(keep_days))
        self._day: Optional[str] = None
        self._handle = None
        self._open_error: Optional[BaseException] = None
        self._pattern = re.compile(
            r"^%s-(\d{4}-\d{2}-\d{2})\.log$" % re.escape(service))
        try:
            self._open_day(today())
        except OSError as exc:
            # Keep the handler installed so a later record can retry after the
            # directory or permission problem is fixed.
            self._open_error = exc

    def _open_day(self, day: str) -> None:
        if day == self._day and self._handle is not None:
            return
        self._close_handle()
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / ("%s-%s.log" % (self.service, day))
        self._handle = open(path, "a", encoding="utf-8", buffering=1)
        self._day = day
        self._prune(day)

    def _close_handle(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:
                pass
        self._handle = None

    def _prune(self, today_text: str) -> None:
        """Keep the newest ``keep_days`` files for this service."""
        try:
            dated = []
            for path in self.directory.glob("%s-*.log" % self.service):
                match = self._pattern.fullmatch(path.name)
                if match:
                    dated.append((match.group(1), path))
            dated.sort(key=lambda item: item[0], reverse=True)
            keep = {day for day, _ in dated[: self.keep_days]}
            keep.add(today_text)
            for day, path in dated:
                if day in keep:
                    continue
                try:
                    path.unlink()
                except OSError:
                    pass
        except OSError:
            # Pruning is best-effort; a full/read-only directory must not break logging.
            pass

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._open_day(today())
            if self._handle is not None:
                # Central redaction: callers may log third-party exception text
                # that contains webhooks or credentials. limit=0 keeps long
                # structured lines intact.
                self._handle.write(redact(self.format(record), limit=0) + "\n")
                self._handle.flush()
            self._open_error = None
        except Exception as exc:
            # Report only the first failure; the stderr handler still carries
            # the record, so repeated tracebacks would just flood the journal.
            if self._open_error is None:
                self._open_error = exc
                self.handleError(record)

    def close(self) -> None:
        self._close_handle()
        super().close()


def setup(service: str, level: int = logging.INFO, console: bool = True,
          root: Optional[Path] = None) -> logging.Logger:
    """Configure process-wide logging once and return a service logger.

    ``root`` is mainly for tests; production uses :func:`log_root`. When file
    logging is unavailable the function still installs the stderr handler and
    prints one warning, then continues.
    """
    name = "ai_invest.%s" % service
    with _lock:
        logger = logging.getLogger(name)
        if service in _configured:
            return logger
        formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATE_FORMAT)
        # Handlers belong to the service logger, not the root logger, so one
        # process that imports several entry points cannot mix their files.
        logger.setLevel(level)
        logger.propagate = False
        handler = DailyFileHandler(root or log_root(), service)
        handler._ai_invest_handler = True
        handler.setFormatter(formatter)
        logger.addHandler(handler)
        if console:
            stream = logging.StreamHandler(sys.stderr)
            stream._ai_invest_handler = True
            stream.setFormatter(formatter)
            logger.addHandler(stream)
        _configured.add(service)
        if handler._open_error is not None:
            logger.warning("file logging unavailable, will retry: %s",
                           exception_text(handler._open_error))
        return logger


def reset() -> None:
    """Detach handlers installed by :func:`setup` (tests / embedded callers)."""
    with _lock:
        for candidate in logging.Logger.manager.loggerDict.values():
            if not isinstance(candidate, logging.Logger):
                continue
            if not candidate.name.startswith("ai_invest."):
                continue
            for handler in list(candidate.handlers):
                if getattr(handler, "_ai_invest_handler", False):
                    candidate.removeHandler(handler)
                    try:
                        handler.close()
                    except Exception:
                        pass
            if not candidate.handlers:
                candidate.propagate = True
                candidate.setLevel(logging.NOTSET)
        _configured.clear()


def _dated_files(directory: Path) -> List[Tuple[str, Path]]:
    files = []
    for path in directory.iterdir():
        if not path.is_file():
            continue
        match = _DATE_RE.search(path.name)
        if match and (path.name.endswith(".log") or ".log." in path.name):
            files.append((match.group(1), path))
    files.sort(key=lambda item: item[0], reverse=True)
    return files


def prune(root: Optional[Path] = None, keep_days: int = DEFAULT_KEEP_DAYS,
          apply: bool = False, patterns: Optional[Sequence[str]] = None
          ) -> List[dict]:
    """List (and optionally delete) date-stamped logs older than ``keep_days``.

    Files are grouped by service prefix so each service keeps its own newest
    ``keep_days`` files. Files without a date in the name are reported but
    never deleted automatically.
    """
    directory = Path(root or log_root())
    report: List[dict] = []
    if not directory.is_dir():
        return report
    wanted = tuple(patterns) if patterns else None
    groups: dict = {}
    for day, path in _dated_files(directory):
        prefix = path.name[: path.name.find(day)].rstrip("-") or path.name
        if wanted and not any(prefix.startswith(item) for item in wanted):
            continue
        groups.setdefault(prefix, []).append((day, path))
    for prefix, items in sorted(groups.items()):
        items.sort(key=lambda item: item[0], reverse=True)
        keep = {day for day, _ in items[: max(1, keep_days)]}
        for day, path in items:
            old = day not in keep
            entry = {"path": str(path), "date": day, "keep": not old, "deleted": False}
            if old and apply:
                try:
                    path.unlink()
                    entry["deleted"] = True
                except OSError as exc:
                    entry["error"] = exception_text(exc, 120)
            report.append(entry)
    return report


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="AI Invest daily log pruning")
    parser.add_argument("--root", type=Path, default=log_root())
    parser.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS)
    parser.add_argument("--apply", action="store_true", help="delete instead of dry-run")
    parser.add_argument("--verify", action="store_true",
                        help="write one test line and report the resolved file")
    args = parser.parse_args(argv)
    if args.verify:
        logger = setup("log-check")
        logger.info("log check: directory=%s retention_days=%s", args.root, args.keep_days)
    report = prune(args.root, args.keep_days, args.apply)
    import json
    print(json.dumps({"root": str(args.root), "keep_days": args.keep_days,
                      "applied": bool(args.apply), "files": report},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
