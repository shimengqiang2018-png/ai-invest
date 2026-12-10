"""Send to Feishu by default and retain acceptance results per channel."""
from concurrent.futures import ThreadPoolExecutor
import sys

try:
    from tools import wecom_notify
    from tools import feishu_notify
except ModuleNotFoundError:
    import wecom_notify
    import feishu_notify


def _send(content, msgtype, to_user=None, channels=None):
    selected = list(dict.fromkeys(('feishu',) if channels is None else channels))
    if not selected:
        raise RuntimeError('尚未配置通知通道')
    if any(channel not in ('wecom', 'feishu') for channel in selected):
        raise ValueError('未知通知通道')

    def deliver(channel):
        if channel == 'wecom':
            return wecom_notify._send(wecom_notify._load_config(), msgtype, content, to_user)
        sender = feishu_notify.send_markdown if msgtype == 'markdown' else feishu_notify.send_text
        return sender(content)

    accepted, failed, responses = [], {}, {}
    with ThreadPoolExecutor(max_workers=len(selected)) as pool:
        futures = {channel: pool.submit(deliver, channel) for channel in selected}
        for channel, future in futures.items():
            try:
                responses[channel] = future.result()
                accepted.append(channel)
            except (Exception, SystemExit) as exc:
                failed[channel] = type(exc).__name__
                print(channel+'通知失败（'+type(exc).__name__+'）', file=sys.stderr)
    if not accepted:
        raise RuntimeError('已配置的通知通道均未受理消息')
    return {**responses[accepted[0]], 'errcode': 0, 'accepted_channels': accepted,
            'failed_channels': failed, 'complete': not failed}


def send_text(content, to_user=None, channels=None):
    return _send(content, 'text', to_user, channels)


def send_markdown(content, to_user=None, channels=None):
    return _send(content, 'markdown', to_user, channels)
