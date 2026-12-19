"""Feishu custom-bot notifications: interactive cards by default, plain text optional."""
import argparse
import base64
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from tools.notification_config import load_environment
except ModuleNotFoundError:
    from notification_config import load_environment

MAX_PAYLOAD_BYTES = 19000
DEFAULT_MESSAGE_FORMAT = 'card'
MESSAGE_FORMATS = ('card', 'text')
HEADER_TEMPLATE = 'blue'  # neutral blue: never infer severity from business data

_FONT_TAG_RE = re.compile(r'</?font\b[^>]*>', re.IGNORECASE)
_MARKDOWN_META_RE = re.compile(r'([\\*_~`\[\]()<>#|])')
_PERCENT_RE = re.compile(
    r'(?P<label>(?:收益率|回报率|年化收益|账户当日收益|账户收益)'
    r'(?:\*\*)?[\s:：=]*(?:\*\*)?)(?P<value>[+-]?\d+(?:\.\d+)?)%')
_URL_RE = re.compile(r'https?://[^\s<>\[\]{}"\']+')
_HEADING_RE = re.compile(r'^#+\s*')
_TITLE_META_RE = re.compile(r'[*_`~\[\]<>#|]')

# Explicit scenario tags win over keyword fallback. This only chooses a card
# title; it never changes body text or implies an incident severity level.
_SCENARIO_TAGS = (
    ('盘前', ('【盘前】',)),
    ('盘中', ('【盘中】',)),
    ('风控', ('【风控】',)),
    ('重规划', ('【重规划】',)),
    ('收盘', ('【收盘】',)),
    ('隔夜', ('【隔夜】',)),
    ('运维', ('【运维】',)),
    ('动量', ('【动量】',)),
)
_SCENARIO_KEYWORDS = (
    ('风控', ('风控', '止损', '风险告警', '仓位超限')),
    ('重规划', ('重规划', '重新规划')),
    ('盘前', ('盘前', '开盘前', '交易计划')),
    ('收盘', ('收盘', '复盘')),
    ('隔夜', ('隔夜', '夜间')),
    ('运维', ('运维', '服务异常', '系统异常', '日志告警', '心跳')),
    ('动量', ('动量', '轮动', '信号扫描')),
    ('盘中', ('盘中', '成交回报', '实时监控')),
)
_SCENARIO_TITLES = {
    '盘前': '盘前', '盘中': '盘中交易', '风控': '风控',
    '重规划': '重规划', '收盘': '收盘复盘', '隔夜': '隔夜',
    '运维': '运维', '动量': '动量',
}


def _resolve_message_format(value=None):
    if value is None or not str(value).strip():
        return DEFAULT_MESSAGE_FORMAT
    fmt = str(value).strip().lower()
    if fmt not in MESSAGE_FORMATS:
        raise ValueError("FEISHU_MESSAGE_FORMAT 仅支持 'card' 或 'text'，当前值为：" + repr(value))
    return fmt


def _load_config():
    env = load_environment()
    return {'webhook_url': env.get('FEISHU_WEBHOOK_URL', '').strip(),
            'sign_secret': env.get('FEISHU_SIGN_SECRET', '').strip(),
            'message_format': _resolve_message_format(env.get('FEISHU_MESSAGE_FORMAT'))}


def is_configured():
    return bool(_load_config()['webhook_url'])


def _scenario(text):
    for label, tags in _SCENARIO_TAGS:
        if any(tag in text for tag in tags):
            return label
    first = next((line.strip() for line in text.splitlines() if line.strip()), '')
    for label, words in _SCENARIO_KEYWORDS:
        if any(word in first for word in words):
            return label
    return ''


def _header_title(text):
    scenario = _scenario(text)
    if scenario:
        return 'AI Invest · ' + _SCENARIO_TITLES[scenario]
    first = next((line.strip() for line in text.splitlines() if line.strip()), '')
    first = _TITLE_META_RE.sub('', _HEADING_RE.sub('', first)).strip()
    if not first:
        return 'AI Invest 通知'
    return ('AI Invest · ' + first)[:32]


def _escape_plain_text(text):
    """Escape Markdown metacharacters so plain text stays literal in a card."""
    return _MARKDOWN_META_RE.sub(r'\\\1', text)


def _normalize_percent_segment(text):
    def replace(match):
        raw = match.group('value')
        try:
            value = Decimal(raw)
        except InvalidOperation:
            return match.group(0)
        if not value.is_finite():
            return match.group(0)
        try:
            rounded = value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            return match.group(0)
        if rounded == 0:
            rounded = abs(rounded)  # never render a misleading -0.00%
        sign = '+' if raw.startswith('+') else ''
        return match.group('label') + sign + format(rounded, 'f') + '%'

    return _PERCENT_RE.sub(replace, text)


def _normalize_percentages(text):
    """Format labeled returns; preserve thresholds, allocations, prices and URLs."""
    pieces, last = [], 0
    for match in _URL_RE.finditer(text):
        pieces.append(_normalize_percent_segment(text[last:match.start()]))
        pieces.append(match.group(0))
        last = match.end()
    pieces.append(_normalize_percent_segment(text[last:]))
    return ''.join(pieces)


def _render_card_body(msgtype, text):
    if msgtype == 'markdown':
        return _FONT_TAG_RE.sub('', _normalize_percentages(text))
    body = _escape_plain_text(_normalize_percentages(text))
    body = re.sub(r'(?m)^(【[^\r\n】]{1,40}】)$', r'**\1**', body)
    return re.sub(r'(?m)^https://8\.133\.225\.219/workspace$',
                  '[查看工作台](https://8.133.225.219/workspace)', body)


def _workspace_link(text):
    for url in _URL_RE.findall(text):
        candidate = url.rstrip('，。；、,.;:!?）】》')
        if '/workspace' in candidate.lower():
            return candidate
    return ''


def _truncation_tail(message_format, workspace_link):
    notice = '内容已截断，仅发送可容纳的部分，完整内容请查看工作台。'
    if message_format == 'text':
        tail = '\n\n[' + notice + ']'
        return tail + ('\n工作台：' + workspace_link if workspace_link else '')
    tail = '\n\n---\n**内容已截断**：' + notice
    if workspace_link:
        tail += '\n[打开工作台](' + workspace_link + ')'
    return tail


def _card_value(title, body):
    return {'msg_type': 'interactive', 'card': {
        'config': {'wide_screen_mode': True},
        'header': {'template': HEADER_TEMPLATE,
                   'title': {'tag': 'plain_text', 'content': title}},
        'elements': [{'tag': 'markdown', 'content': body}]}}


def _payload(msgtype, content, secret, *, message_format=None):
    """Build a payload. The 3-positional-argument call signature is unchanged."""
    if not isinstance(content, str) or not content.strip():
        raise ValueError('飞书通知内容不能为空')
    fmt = _resolve_message_format(message_format)
    signature = {}
    if secret:
        timestamp = str(int(time.time()))
        key = (timestamp+'\n'+secret).encode()
        signature = {'timestamp': timestamp,
                     'sign': base64.b64encode(hmac.new(key, digestmod=hashlib.sha256).digest()).decode()}

    title = _header_title(content)
    truncation_tail = _truncation_tail(fmt, _workspace_link(content))

    def encode(text, tail=''):
        if fmt == 'text':
            value = {'msg_type': 'text', 'content': {'text': text + tail}}
        else:
            value = _card_value(title, _render_card_body(msgtype, text) + tail)
        return json.dumps({**signature, **value}, ensure_ascii=False).encode('utf-8')

    body = encode(content)
    if len(body) <= MAX_PAYLOAD_BYTES:
        return body
    if len(encode('', truncation_tail)) > MAX_PAYLOAD_BYTES:
        truncation_tail = _truncation_tail(fmt, '')
    if len(encode('', truncation_tail)) > MAX_PAYLOAD_BYTES:
        truncation_tail = ''
    low, high = 0, len(content)
    while low < high:
        middle = (low+high+1)//2
        if len(encode(content[:middle], truncation_tail)) <= MAX_PAYLOAD_BYTES:
            low = middle
        else:
            high = middle-1
    return encode(content[:low], truncation_tail)


class DeliveryUnknown(RuntimeError):
    """The request may have reached the bot, but there was no reliable receipt."""


def _send(cfg, msgtype, content):
    url = cfg['webhook_url']
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != 'https' or parsed.hostname not in ('open.feishu.cn', 'open.larksuite.com')
            or not parsed.path.startswith('/open-apis/bot/v2/hook/')):
        raise ValueError('飞书Webhook配置无效')
    data = _payload(msgtype, content, cfg.get('sign_secret', ''),
                    message_format=cfg.get('message_format'))
    request = urllib.request.Request(url, data=data,
                                     headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            result = json.loads(response.read().decode('utf-8'))
    except (OSError, ValueError, http.client.HTTPException) as exc:
        raise DeliveryUnknown('飞书通知请求失败（'+type(exc).__name__+'）') from None
    codes = [result[key] for key in ('code', 'StatusCode') if key in result] if isinstance(result, dict) else []
    if not codes or any(type(code) is not int for code in codes) or (0 in codes and any(codes)):
        raise DeliveryUnknown('飞书通知应答缺失或不一致')
    if any(codes):
        raise RuntimeError('飞书通知未受理（状态码'+str(codes)+'）')
    return {'errcode': 0, 'channel': 'feishu', 'response': result}


def send_text(content):
    return _send(_load_config(), 'text', content)


def send_markdown(content):
    return _send(_load_config(), 'markdown', content)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-t', '--text')
    parser.add_argument('-m', '--markdown')
    args = parser.parse_args()
    send_markdown(args.markdown) if args.markdown else send_text(args.text or 'AI Invest 飞书通知接入验证')
    print('飞书已受理通知')


if __name__ == '__main__':
    main()
