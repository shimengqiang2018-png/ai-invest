"""Codex notify command forwarding the existing hook and a Feishu completion summary."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

try:
    from tools import feishu_notify
except ModuleNotFoundError:
    import feishu_notify


def completion_message(event):
    if not isinstance(event, dict) or event.get('type') != 'agent-turn-complete':
        return None
    cwd = event.get('cwd')
    project = Path(cwd).name if isinstance(cwd, str) and cwd else 'Codex'
    summary = event.get('last-assistant-message')
    if not isinstance(summary, str) or not summary.strip():
        summary = '任务已完成，请查看Codex中的结果。'
    summary = re.sub(r'https://(?:open\.feishu\.cn|open\.larksuite\.com)/open-apis/bot/\S+',
                     '[Webhook已隐藏]', summary)
    summary = re.sub(r'\bsk-[A-Za-z0-9_-]{10,}', '[密钥已隐藏]', summary)
    summary = re.sub(r'https://qyapi\.weixin\.qq\.com/\S+', '[Webhook已隐藏]', summary)
    return 'Codex任务完成\n'+project+'\n\n'+summary[:2500]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--settings', type=Path,
                        default=Path.home()/'.codex/notify-config.json')
    parser.add_argument('--worker', action='store_true')
    parser.add_argument('notification')
    args = parser.parse_args(argv)
    if args.worker:
        try:
            message = completion_message(json.loads(args.notification))
            if message is not None:
                feishu_notify.send_text(message)
                print('Codex飞书通知已受理', flush=True)
            return 0
        except Exception as exc:
            print('Codex飞书通知失败（'+type(exc).__name__+'）', file=sys.stderr, flush=True)
            return 1

    settings = json.loads(args.settings.read_text())
    original = settings.get('original_notify', [])
    args.settings.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    log_path = args.settings.parent/'notifications.log'
    descriptor = os.open(log_path, os.O_WRONLY|os.O_CREAT|os.O_APPEND, 0o600)
    with os.fdopen(descriptor, 'ab') as log:
        if original:
            try:
                subprocess.Popen([*original, args.notification], stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log, start_new_session=True)
            except OSError as exc:
                log.write(('Codex原通知命令启动失败（'+type(exc).__name__+'）\n').encode())
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), '--worker',
                          '--settings', str(args.settings), args.notification],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
