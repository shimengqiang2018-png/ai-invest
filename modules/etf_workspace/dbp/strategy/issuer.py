"""Independent issuer identity for a missing (never contradictory) vendor security list."""

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import NamedTemporaryFile
import unicodedata
from urllib.parse import urlencode
from urllib.request import Request, urlopen

if __name__ != "__main__":
    from . import feeds

BASE = "https://www.gffunds.com.cn/jjgg/zdsj/"
CNINFO_QUERY = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_FILES = "https://static.cninfo.com.cn/finalpage/"
GF_ORG = "jjjl0000065"
TITLES = {
    "159941": "广发纳斯达克100交易型开放式指数证券投资基金二级市场交易价格溢价风险提示及停复牌公告",
    "513100": "国泰基金管理有限公司关于纳斯达克100交易型开放式指数证券投资基金二级市场交易价格溢价风险提示及临时停牌公告",
    "513500": "博时标普500交易型开放式指数证券投资基金溢价风险提示及停复牌公告",
}
SSE = "https://www.sse.com.cn"
SSE_QUERY = ("https://query.sse.com.cn/commonQuery.do?sqlId=COMMON_PL_JJXX_JJGG_NEW_L"
             "&isPagination=true&SECURITY_CODE={symbol}&START_DATE={day}&END_DATE={day}"
             "&pageHelp.pageSize=30&pageHelp.pageNo=1")
PDF_PATH = r"(\d{6}/P\d{21}\.pdf)"
WHEEL = Path("/opt/ai-invest-dbp-deps/pypdf-7.4.2-py3-none-any.whl")
WHEEL_SHA256 = "50c057d2928b337757944aff50d9da4f72666381f9f94f3684f490f1380bd3f7"


def _read(url, *, form=None):
    headers = {"User-Agent": "Mozilla/5.0"}
    if "sse.com.cn/" in url:
        headers["Referer"] = SSE + "/"
    if url == CNINFO_QUERY or url.startswith(CNINFO_FILES):
        headers["Referer"] = "https://www.cninfo.com.cn/"
    data = urlencode(form).encode() if form else None
    with urlopen(Request(url, headers=headers, data=data), timeout=feeds.remaining(2)) as response:
        if response.geturl() != url:
            raise ValueError("issuer_redirect")
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("issuer_oversize")
    return raw


def _normalize(text):
    return unicodedata.normalize("NFKC", "".join(text.split()))


def _url_pattern(symbol, day):
    stamp = day.replace("-", "")
    if symbol == "159941":
        primary = re.escape(BASE + stamp[:6]) + r"/P\d{21}\.pdf"
        alternate = re.escape(CNINFO_FILES + day) + r"/[0-9]{10,15}\.PDF"
        return f"(?:{primary}|{alternate})"
    prefix = f"{SSE}/disclosure/fund/announcement/c/new/{day}/{symbol}_{stamp}_"
    return re.escape(prefix) + r"[a-zA-Z0-9]+\.pdf"


def _listing(url, symbol, day, archive, **kwargs):
    """Keep the response even when a dated entry is missing or invalid."""
    from . import quote_evidence
    from ..store import now_cn

    raw = _read(url, **kwargs)
    if archive:
        digest = hashlib.sha256(raw).hexdigest()
        stamp = now_cn().isoformat()
        target = archive / f"issuer-{symbol}-{digest}.raw"
        if not target.exists():
            quote_evidence.write(target, raw)
        quote_evidence.save(archive / f"issuer-{symbol}-{stamp.replace(':', '')}-{digest}.meta",
                            dict(at=stamp, day=day, url=url, form=kwargs.get("form"), sha256=digest))
    return raw


def _cninfo_url(day, archive=None):
    """Only the dated GF fund disclosure. The PDF must still match the entire vendor text."""
    form = dict(column="fund", tabName="fulltext", stock=f"159941,{GF_ORG}", pageNum=1,
                pageSize=30, seDate=f"{day}~{day}", isHLtitle="false")
    result = json.loads(_listing(CNINFO_QUERY, "159941", day, archive, form=form))
    rows = result.get("announcements")
    if (not rows or result.get("hasMore") is not False or result.get("totalAnnouncement") != len(rows)
            or any(r["secCode"] != "159941" or r["orgId"] != GF_ORG for r in rows)):
        raise ValueError("cninfo_listing_unverified")
    candidates = [r for r in rows if re.search(r"停牌|复牌|停复|临时交易", _normalize(r["announcementTitle"]))]
    if len(candidates) != 1 or _normalize(candidates[0]["announcementTitle"]) != TITLES["159941"]:
        raise ValueError("cninfo_notice_missing_or_ambiguous")
    row = candidates[0]
    identifier = row["announcementId"]
    if (not re.fullmatch(r"[0-9]{10,15}", identifier) or row["adjunctType"] != "PDF"
            or row["adjunctUrl"] != f"finalpage/{day}/{identifier}.PDF"):
        raise ValueError("cninfo_attachment_mismatch")
    return f"{CNINFO_FILES}{day}/{identifier}.PDF"


def _pdf_url(symbol, day, archive=None):
    if symbol.startswith("5"):
        url = SSE_QUERY.format(symbol=symbol, day=day)
        rows = json.loads(_listing(url, symbol, day, archive))["pageHelp"]["data"]
        for row in rows:
            title = _normalize(row["TITLE"])
            if (row["SECURITY_CODE"] == symbol and row["SSEDATE"] == day
                    and re.search(r"停牌|复牌|停复|临时交易", title) and title != TITLES[symbol]):
                raise ValueError("exchange_notice_conflict")
        urls = [SSE + r["URL"] for r in rows if r["SECURITY_CODE"] == symbol and r["SSEDATE"] == day
                and _normalize(r["TITLE"]) == TITLES[symbol]]
        if len(urls) != 1 or not re.fullmatch(_url_pattern(symbol, day), urls[0]):
            raise ValueError("exchange_notice_missing_or_ambiguous")
        return urls[0]

    # The issuer publishes its dated list in reverse order, 18 entries per page.
    for index in range(4):
        url = BASE + (f"index_{index}.shtml" if index else "")
        html = _listing(url, symbol, day, archive).decode()
        rows = re.findall(r'<span>(\d{4}-\d\d-\d\d)</span>\s*<a href="\./' + PDF_PATH +
                          r'"[^>]*?title="([^"]+)"', html)
        if not rows:
            raise ValueError("issuer_list_invalid")
        matches = []
        for stamp, path, title in rows:
            title = _normalize(title)
            if stamp != day or "广发纳斯达克100" not in title or not re.search(r"停牌|复牌|停复", title):
                continue
            if title != TITLES[symbol] or not path.startswith(day[:7].replace("-", "") + "/"):
                raise ValueError("issuer_notice_conflict")
            matches.append(path)
        if len(matches) > 1:
            raise ValueError("issuer_notice_conflict")
        if matches:
            return BASE + matches[0]
        if rows[-1][0] < day:
            break
    # The issuer index can lag behind the disclosure platform in the morning.
    # A contradictory PDF or malformed index must never trigger another interpretation.
    return _cninfo_url(day, archive)


def _extract(raw):
    if not raw.startswith(b"%PDF-"):
        raise ValueError("issuer_not_pdf")
    if WHEEL.exists() and hashlib.sha256(WHEEL.read_bytes()).hexdigest() != WHEEL_SHA256:
        raise ValueError("issuer_parser_digest")
    # Bound the PDF parser separately from the scheduler. Do not pass service secrets.
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), str(WHEEL)],
        input=raw, env={}, capture_output=True, timeout=feeds.remaining(3),
    )
    if proc.returncode or not proc.stdout:
        raise ValueError("issuer_pdf_unreadable")
    return proc.stdout.decode()


def confirm(symbol, target, body, text, *, archive=None):
    day = target.isoformat()
    code = symbol[2:]
    if (code not in TITLES or feeds.code(code) != symbol
            or _normalize(body.get("notice_title", "")) != TITLES[code]
            or str(body.get("notice_date"))[:10] != day or not _normalize(text).startswith(TITLES[code])):
        raise ValueError("issuer_identity_unsupported")
    url = _pdf_url(code, day, archive)
    raw = _read(url)
    digest = hashlib.sha256(raw).hexdigest()
    if archive:
        archive.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=archive, delete=False) as out:
            tmp = Path(out.name)
            try:
                out.write(raw)
                out.flush()
                tmp.replace(archive / f"{code}-{digest}.pdf")
            finally:
                tmp.unlink(missing_ok=True)
    document = _normalize(_extract(raw))
    if document != _normalize(text) or re.findall(r"(?:基金|交易|交易所|证券)代码:(\d{6})(?!\d)", document) != [code]:
        raise ValueError("issuer_content_mismatch")
    return dict(url=url, day=day, symbol=code, pdf_sha256=digest,
                text_sha256=hashlib.sha256(document.encode()).hexdigest())


def verify(record, symbol, day):
    if (symbol not in TITLES or record["symbol"] != symbol or record["day"] != day
            or not re.fullmatch(_url_pattern(symbol, day), record["url"])
            or not all(re.fullmatch("[a-f0-9]{64}", record[k]) for k in ("pdf_sha256", "text_sha256"))):
        raise ValueError("发行人凭据不符")


if __name__ == "__main__":
    import io
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (384 * 1024**2,) * 2)
    sys.path.insert(0, sys.argv[1])
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(sys.stdin.buffer.read()))
    if 1 <= len(reader.pages) <= 5:
        sys.stdout.buffer.write("".join(p.extract_text() for p in reader.pages)[:50000].encode())
