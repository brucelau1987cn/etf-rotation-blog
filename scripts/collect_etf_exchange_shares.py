#!/usr/bin/env python3
"""Collect exchange-reported ETF shares into an independent append-only archive."""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import importlib.util
import json
import os
import re
import shlex
import signal
import stat
import sys
import tempfile
import threading
import time
import tomllib
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime, time as daytime, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import parse_qsl, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

if __package__:
    from . import formal_etf_pool as pool
else:
    spec = importlib.util.spec_from_file_location('_shares_formal_policy', Path(__file__).with_name('formal_etf_pool.py'))
    if spec is None or spec.loader is None:
        raise ImportError('formal ETF pool policy unavailable')
    pool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pool)

CN = ZoneInfo('Asia/Shanghai')
ROOT = Path(__file__).resolve().parents[1]
CALENDAR = 'https://etf.peekabo.cc/api/public/v1/market-calendar'
SSE = 'https://query.sse.com.cn/commonQuery.do'
SZSE = 'https://fund.szse.cn/api/report/ShowReport/data'
SSE_QUERY = 'COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L'
SZ_NOTICE = '该字段T日晚间更新的T日规模仅供参考，以T+1日早间更新的T日规模为准'
WINDOW = daytime(9, 10)
LOOKAROUND = 21
MAX_PAGES = 80
MAX_RESPONSE = 2_000_000
TOTAL_SECONDS = 165
ARCHIVE_RESERVE_SECONDS = 62  # Five 12s HTTP operations for SSE alone, plus local overhead.
LOFS = {'162411', '164824'}
REQUESTED = {'159663': 'XSHE', '512980': 'XSHG', '159723': 'XSHE', '515170': 'XSHG',
             '563230': 'XSHG', '159227': 'XSHE'}


class CollectionError(ValueError):
    """An actionable failure whose message is safe to print."""


def require(condition, message):
    if not condition:
        raise CollectionError(message)


def strict_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, 'duplicate JSON key')
            result[key] = value
        return result

    def invalid(_):
        raise CollectionError('non-finite JSON constant')

    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique, parse_constant=invalid, parse_float=Decimal)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise CollectionError('invalid JSON response') from exc
    except (ValueError, InvalidOperation) as exc:
        if isinstance(exc, CollectionError):
            raise
        raise CollectionError('invalid JSON number') from exc


def day(value, field):
    require(pool.iso_day(value) is not None, f'{field}: expected YYYY-MM-DD')
    return date.fromisoformat(value)


def code(value):
    if not (isinstance(value, str) and re.fullmatch(r'[0-9]{6}', value)):
        raise CollectionError('invalid six-digit ETF code')
    return value


def name(value):
    if not (isinstance(value, str) and 0 < len(value.strip()) <= 160
            and not any(ord(ch) < 32 or 0xd800 <= ord(ch) <= 0xdfff for ch in value)):
        raise CollectionError('invalid ETF name')
    return value.strip()


def integer(value, field):
    require(type(value) is int and value > 0, f'{field}: expected positive integer')
    return value


def shares(value):
    if type(value) is int or isinstance(value, Decimal):
        value = str(value)
    require(isinstance(value, str) and len(value) <= 40 and re.fullmatch(
        r'(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?', value), 'invalid 万份 value')
    with localcontext() as context:
        context.prec = 48
        units = Decimal(value.replace(',', '')) * 10000
        # D1 REST JSON readers must also be able to round-trip every integer exactly.
        require(units == units.to_integral_value() and units <= 2**53 - 1, '万份 value is not a safe integer share count')
    return int(units)


def member_scope(evaluation_date):
    formal = {k: v[0] for k, v in (pool.LEGACY_MEMBERS | pool.active_new_members(evaluation_date)).items() if k not in LOFS}
    result = {'SSE': {}, 'SZSE': {}}
    for identifier, exchange in (REQUESTED | formal).items():
        require(exchange in {'XSHG', 'XSHE'}, 'unsupported formal pool exchange')
        result['SSE' if exchange == 'XSHG' else 'SZSE'][code(identifier)] = (
            'formal' if identifier in formal else 'observation')
    return result


class Budget:
    def __init__(self, seconds: float = TOTAL_SECONDS, *, monotonic=None, deadline: float | None = None):
        self.clock = time.monotonic if monotonic is None else monotonic
        self.deadline = self.clock() + seconds if deadline is None else deadline

    def before_reserve(self, seconds):
        return Budget(monotonic=self.clock, deadline=self.deadline - seconds)

    def remaining(self):
        seconds = self.deadline - self.clock()
        require(seconds > 0, 'shared collection/write deadline exceeded')
        return min(12, seconds)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@contextmanager
def http_deadline(timeout):
    # Socket timeouts measure inactivity, not elapsed time (e.g. a slow body).
    # For the CLI, interrupt the whole urllib operation; don't take over a host
    # application's alarm or try to install a signal handler in a worker thread.
    if threading.current_thread() is not threading.main_thread() or any(signal.getitimer(signal.ITIMER_REAL)):
        yield
        return

    def expired(signum, frame):
        raise CollectionError('HTTP operation deadline exceeded')

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, timeout)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def insert_handler(request, on_send):
    class Connection(HTTPSConnection):
        def send(self, data):
            # http.client sends the headers first, then this exact bytes body.
            # A failed body send may have sent a prefix, so treat it as uncertain.
            if data is request.data:
                on_send()
            super().send(data)

    class Handler(HTTPSHandler):
        def https_open(self, req):
            return self.do_open(Connection, req)  # Keep HTTPSConnection's default TLS verification.

    return Handler()


# HTTPResponse.read() tolerates EOF in the final chunk line and trailer.
# Read just the chunk frame here; urllib still owns TLS, headers and the socket.
_HTTP_TOKEN = rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
_CHUNK_EXTENSION = (rb'(?:[ \t]*;[ \t]*' + _HTTP_TOKEN
                    + rb'(?:[ \t]*=[ \t]*(?:' + _HTTP_TOKEN
                    + rb'|"(?:[\t !#-\[\]-~\x80-\xff]|\\[\t \x21-\x7e\x80-\xff])*"))?)*')
_CHUNK_LINE = re.compile(rb'([0-9A-Fa-f]+)' + _CHUNK_EXTENSION + rb'\r\n')
_TRAILER_LINE = re.compile(_HTTP_TOKEN + rb':[\t \x21-\x7e\x80-\xff]*\r\n')


def read_chunked(stream):
    def line():
        # Match HTTPResponse's existing per-line limit. Bound stored data by
        # MAX_RESPONSE and elapsed time by the enclosing HTTP deadline.
        value = stream.readline(65537)
        require(len(value) <= 65536 and value.endswith(b'\r\n'),
                'invalid or truncated chunked response framing')
        return value

    body = bytearray()
    while True:
        size_line = _CHUNK_LINE.fullmatch(line())
        if size_line is None:
            raise CollectionError('invalid chunked response size line')
        digits = size_line[1].lstrip(b'0') or b'0'
        require(len(digits) <= len(f'{MAX_RESPONSE:x}'), 'oversized chunked HTTP response')
        size = int(digits, 16)
        require(size <= MAX_RESPONSE - len(body), 'oversized chunked HTTP response')
        if size == 0:
            while True:
                trailer = line()
                if trailer == b'\r\n':
                    return bytes(body)
                require(_TRAILER_LINE.fullmatch(trailer) is not None, 'invalid chunked response trailer')
        block = stream.read(size)
        require(len(block) == size and stream.read(2) == b'\r\n', 'invalid or truncated chunked response data')
        body.extend(block)


def transport(request, timeout, *, on_send=None):
    # Separate Request objects; neither an inherited proxy nor a redirect can forward credentials.
    handlers = [ProxyHandler({}), NoRedirect()]
    if on_send is not None:
        handlers.append(insert_handler(request, on_send))
    with http_deadline(timeout):
        with build_opener(*handlers).open(request, timeout=timeout) as response:
            require(response.status == 200, 'unexpected HTTP status')
            headers = response.headers
            require(not headers.defects, 'malformed HTTP response headers')
            lengths = headers.get_all('Content-Length', [])
            encodings = headers.get_all('Transfer-Encoding', [])
            require(not (lengths and encodings), 'ambiguous HTTP response framing')
            size = None
            if lengths:
                require(len(lengths) == 1 and re.fullmatch(r'[0-9]+', lengths[0].strip(' \t')),
                        'invalid or duplicate HTTP Content-Length')
                digits = lengths[0].strip(' \t').lstrip('0') or '0'
                require(len(digits) <= len(str(MAX_RESPONSE)), 'oversized HTTP response')
                size = int(digits)
                require(size <= MAX_RESPONSE, 'oversized HTTP response')
            if encodings:
                require(len(encodings) == 1 and encodings[0].strip(' \t').lower() == 'chunked'
                        and response.version >= 11, 'unsupported HTTP Transfer-Encoding')
                raw = read_chunked(response.fp)
            else:
                raw = response.read(MAX_RESPONSE + 1)
            # HTTPResponse.read(n) can return a short body without raising IncompleteRead.
            require(size is None or len(raw) == size, 'HTTP Content-Length does not match body (truncated response)')
            return response.geturl(), raw


def url_key(url):
    try:
        p = urlsplit(url)
        require(not p.fragment and '#' not in url, 'response URL has a fragment')
        return (p.scheme, p.netloc, p.path, sorted(parse_qsl(p.query, keep_blank_values=True, strict_parsing=True)))
    except ValueError as exc:
        raise CollectionError('invalid response URL') from exc


def fetch(request, budget, get, *, on_send=None):
    timeout = budget.remaining()

    def mark_sent():
        budget.remaining()  # Connection setup also consumes the absolute budget.
        if on_send is not None:
            on_send()

    try:
        if get is transport and on_send is not None:
            final_url, raw = transport(request, timeout, on_send=mark_sent)
        else:
            if on_send is not None:
                mark_sent()  # A supplied transport owns the request after dispatch.
            final_url, raw = get(request, timeout)
    except CollectionError:
        raise
    except URLError as exc:
        raise CollectionError('HTTP request failed') from exc
    except (OSError, HTTPException, ValueError) as exc:
        raise CollectionError('HTTP transport failed') from exc
    budget.remaining()
    require(url_key(final_url) == url_key(request.full_url), 'response URL does not match request')
    require(isinstance(raw, bytes) and 0 < len(raw) <= MAX_RESPONSE, 'empty or oversized response')
    return raw


@dataclass(frozen=True)
class Page:
    source: str
    number: int
    url: str
    raw: bytes

    @property
    def sha256(self):
        return hashlib.sha256(self.raw).hexdigest()


@dataclass(frozen=True)
class Observation:
    source: str
    code: str
    name: str
    scope: str
    actual_date: str
    report_date: str
    shares: int
    status: str
    confirmation_window: str | None
    notice_verified: int
    page_number: int
    page_sha256: str


@dataclass(frozen=True)
class Batch:
    captured_at: str
    requested: str | None
    sse_only: bool
    expected_date: str
    rows: tuple[Observation, ...]
    evidence: tuple[Page, ...]

    @property
    def pages(self):
        return {source: tuple(p for p in self.evidence if p.source == source)
                for source in ('calendar', 'SSE', 'SZSE')}


class PublicReads:
    def __init__(self, budget, get):
        self.budget, self.get = budget, get
        self.pages = []

    def read(self, source, number, endpoint, params, *, referer=None):
        headers = {'User-Agent': 'ETF-Exchange-Shares/1.0', 'Accept': 'application/json', 'Cache-Control': 'no-cache'}
        if referer:
            headers['Referer'] = referer
        request = Request(f'{endpoint}?{urlencode(params)}', headers=headers)
        raw = fetch(request, self.budget, self.get)
        page = Page(source, number, request.full_url, raw)
        self.pages.append(page)
        return page, strict_json(raw)


def calendar(reads, start, limit, *, required_days):
    first = start.isoformat()
    _, result = reads.read('calendar', 1, CALENDAR, {'market': 'CN_A', 'from': first, 'limit': limit})
    require(isinstance(result, dict) and result.get('market') == 'CN_A' and result.get('from') == first,
            'calendar response identity mismatch')
    records = result.get('sessions')
    if not (isinstance(records, list) and type(result.get('count')) is int
            and required_days <= len(records) == result['count'] <= limit):
        raise CollectionError('calendar does not cover the required interval')
    opens = []
    for i, record in enumerate(records):
        expected = start + timedelta(days=i)
        require(isinstance(record, dict) and record.get('market') == 'CN_A'
                and day(record.get('trade_date'), 'calendar trade_date') == expected, 'calendar date gap or identity mismatch')
        value = record.get('is_open')
        require(type(value) in (int, bool) and value in (0, 1), 'calendar invalid is_open')
        if value:
            opens.append(expected)
    return opens


def next_window(opens, actual):
    following = next((session for session in opens if session > actual), None)
    return datetime.combine(following, WINDOW, tzinfo=CN) if following is not None else None


def complete(found, scope):
    missing = sorted(scope.keys() - found.keys())
    require(not missing, f'coverage {len(scope) - len(missing)}/{len(scope)}; missing {",".join(missing)}')
    return [found[k] for k in sorted(scope)]


def add_row(found, row):
    require(row.code not in found, 'duplicate ETF code in exchange result')
    found[row.code] = row


def read_sse(reads, actual, scope):
    iso = actual.isoformat()
    page, obj = reads.read('SSE', 1, SSE, {'sqlId': SSE_QUERY, 'STAT_DATE': iso, 'isPagination': 'true',
        'pageHelp.pageSize': 2000, 'pageHelp.pageNo': 1, 'pageHelp.beginPage': 1,
        'pageHelp.cacheSize': 1, 'pageHelp.endPage': 1}, referer='https://www.sse.com.cn/')
    require(isinstance(obj, dict) and obj.get('sqlId') == SSE_QUERY
            and not any(obj.get(key) for key in ('actionErrors', 'fieldErrors')), 'invalid SSE report identity or error')
    help_ = obj.get('pageHelp')
    rows = obj.get('result')
    if not (isinstance(help_, dict) and isinstance(rows, list)):
        raise CollectionError('SSE result/pageHelp absent')
    total = help_.get('total')
    require(total != 0, 'SSE has zero rows; shares not published for this session')
    require(integer(total, 'SSE total') == len(rows) <= 2000
            and integer(help_.get('pageNo'), 'SSE pageNo') == 1
            and integer(help_.get('pageCount'), 'SSE pageCount') == 1
            and integer(help_.get('pageSize'), 'SSE pageSize') == 2000
            and ('data' not in help_ or help_['data'] == rows), 'SSE pagination or mirrored result mismatch')
    found = {}
    digest = page.sha256
    for row in rows:
        require(isinstance(row, dict) and day(row.get('STAT_DATE'), 'SSE STAT_DATE') == actual, 'SSE mixed STAT_DATE')
        identifier = code(row.get('SEC_CODE'))
        add_row(found, Observation('SSE', identifier, name(row.get('SEC_NAME')), scope.get(identifier, ''),
                                    iso, iso, shares(row.get('TOT_VOL')), 'daily_published', None, 0, 1, digest))
    return complete(found, scope)


def cell(value, pattern, field):
    m = re.fullmatch(pattern, value.strip(), re.IGNORECASE) if isinstance(value, str) else None
    if m is None:
        raise CollectionError(f'SZSE invalid {field} HTML')
    return m[1]


def read_szse(reads, now, opens, minimum, requested, scope):
    from html import unescape

    found = {}
    first = None
    window = None
    status = 'provisional'
    for number in range(1, MAX_PAGES + 1):
        page, obj = reads.read('SZSE', number, SZSE, {'SHOWTYPE': 'JSON', 'CATALOGID': '1000_lf',
            'TABKEY': 'tab1', 'selectJjlb': 'ETF', 'PAGENO': number}, referer='https://fund.szse.cn/')
        require(isinstance(obj, list) and all(isinstance(t, dict) and isinstance(t.get('metadata'), dict) for t in obj),
                'invalid SZSE report envelope')
        tables = [t for t in obj if t['metadata'].get('tabkey') == 'tab1']
        require(len(tables) == 1 and 'error' in tables[0] and tables[0]['error'] is None, 'SZSE tab1 is missing, duplicated or errored')
        meta, rows = tables[0]['metadata'], tables[0].get('data')
        require(meta.get('catalogid') == '1000_lf' and integer(meta.get('pageno'), 'SZSE pageno') == number,
                'SZSE catalog or page mismatch')
        limit = integer(meta.get('pagesize'), 'SZSE pagesize')
        count = integer(meta.get('recordcount'), 'SZSE recordcount')
        pages = integer(meta.get('pagecount'), 'SZSE pagecount')
        require(number <= pages <= MAX_PAGES and pages == (count + limit - 1) // limit
                and isinstance(rows, list) and len(rows) == min(limit, count - (number - 1) * limit), 'SZSE pagination/count mismatch')
        report = day(meta.get('subname'), 'SZSE report date')
        cols = meta.get('cols')
        column = cols.get('dqgm') if isinstance(cols, dict) else None
        if not isinstance(column, str):
            raise CollectionError('SZSE missing dqgm column')
        text = unescape(re.sub(r'<[^>]*>', '', column)).strip()
        match = re.search(r'[（(]([0-9]{4}-[0-9]{2}-[0-9]{2})[）)]$', text)
        if match is None or not re.search(r'[（(]万份[）)]', text):
            raise CollectionError('SZSE missing dqgm value date or 万份 unit')
        actual = day(match[1], 'SZSE dqgm date')
        notice = SZ_NOTICE in text
        snapshot = (pages, limit, count, report, actual, notice)
        if first is None:
            first = snapshot
            if requested is not None:
                require(actual == requested, f'SZSE actual {actual} differs from requested {requested}; latest table only')
            else:
                require(actual >= minimum, f'SZSE actual {actual} is stale; minimum due session {minimum}')
            require(actual in opens and actual <= report <= now.date(), 'SZSE invalid actual/report calendar dates')
            window = next_window(opens, actual)
            status = 'next_session_window_elapsed' if notice and window is not None and now >= window else 'provisional'
        else:
            require(snapshot == first, 'SZSE snapshot changed during pagination')
        digest = page.sha256
        for row in rows:
            require(isinstance(row, dict) and row.get('jjlb') == 'ETF', 'SZSE report contains a non-ETF entity')
            identifier = code(cell(row.get('sys_key'), r'<a\b[^>]*>\s*<u>([0-9]{6})</u>\s*</a>', 'sys_key'))
            label = name(unescape(cell(row.get('jjjcurl'), r'<a\b[^>]*>\s*<u>([^<>]+)</u>\s*</a>', 'jjjcurl')))
            units = shares(cell(row.get('dqgm'), r'<a\b[^>]*>([^<>]+)</a>', 'dqgm'))
            add_row(found, Observation('SZSE', identifier, label, scope.get(identifier, ''), actual.isoformat(),
                                        report.isoformat(), units, status, window.isoformat() if window else None,
                                        int(notice), number, digest))
        if number == pages:
            require(len(found) == count, 'SZSE final result count mismatch')
            return complete(found, scope)
    raise CollectionError('SZSE pagination limit exceeded')


def collect(now, budget, get=transport, *, requested=None, sse_only=False):
    require(now.tzinfo is not None and now.utcoffset() is not None, 'clock must be timezone-aware')
    now = now.astimezone(CN)
    today = now.date()
    explicit = day(requested, '--date') if requested is not None else None
    require(explicit is None or explicit <= today, '--date is in the future')
    reads = PublicReads(budget, get)
    if explicit:
        limit = 1 if sse_only else LOOKAROUND + 1
        opens = calendar(reads, explicit, limit, required_days=min(limit, (today - explicit).days + 1))
        require(explicit in opens, f'{explicit} is not an open session')
        target = explicit
    else:
        start = today - timedelta(days=LOOKAROUND)
        opens = calendar(reads, start, 2 * LOOKAROUND + 1, required_days=LOOKAROUND + 1)
        due = [previous for previous, following in zip(opens, opens[1:])
               if now >= datetime.combine(following, WINDOW, tzinfo=CN)]
        require(due, 'calendar cannot establish a due disclosure session')
        target = due[-1]
    budget.remaining()  # Calendar validation is part of the collection stage.
    scope = member_scope(today.isoformat())
    rows, errors = [], {}
    # Only keep the evidence for sources admitted to the batch.
    evidence = list(reads.pages)
    readers = [('SSE', lambda: read_sse(reads, target, scope['SSE']))]
    if not sse_only:
        readers.append(('SZSE', lambda: read_szse(reads, now, opens, target, explicit, scope['SZSE'])))
    for source, read in readers:
        start = len(reads.pages)
        try:
            accepted = read()
            budget.remaining()
        except CollectionError as exc:
            errors[source] = f'target {target}: {exc}'
        else:
            rows.extend(accepted)
            evidence.extend(reads.pages[start:])
    return Batch(now.isoformat(timespec='microseconds'), requested, sse_only, target.isoformat(), tuple(rows), tuple(evidence)), errors


TABLE = 'etf_exchange_share_observations'
COLUMNS = ('batch_id', *(f.name for f in fields(Observation)), 'captured_at', 'evidence_json')
# Column names are static code constants. Values always travel in bound parameters.
JSON_COLUMNS = ', '.join(f"json_extract(value, '$.{col}')" for col in COLUMNS)
INSERT = (f'INSERT INTO {TABLE} ({", ".join(COLUMNS)}) '
          f'SELECT {JSON_COLUMNS} FROM json_each(?) WHERE 1 '
          'ON CONFLICT(batch_id, source, code) DO NOTHING')
READ_PAGE = 24
READBACK = (f'SELECT {", ".join(COLUMNS)} FROM {TABLE} WHERE batch_id = ? '
            f'ORDER BY source, code LIMIT {READ_PAGE} OFFSET ?')
MAX_D1_BYTES = 95_000
MAX_FROZEN = 32_000_000
CREDENTIALS = Path('/root/.hermes/credentials')


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(obj):
    return hashlib.sha256(canonical(obj)).hexdigest()


def page_manifest(batch):
    return [dict(source=p.source, number=p.number, url=p.url, sha256=p.sha256) for p in batch.evidence]


def batch_id(batch):
    return digest(dict(version=1, captured_at=batch.captured_at, requested=batch.requested, sse_only=batch.sse_only,
                       expected_date=batch.expected_date, pages=page_manifest(batch), rows=[asdict(r) for r in batch.rows]))


def archive(batch, query):
    require(batch.rows, 'cannot archive an empty batch')
    identifier = batch_id(batch)
    ordered = sorted(batch.rows, key=lambda r: (r.source, r.code))
    require(len({(r.source, r.code) for r in ordered}) == len(ordered), 'duplicate code in batch')
    manifest = canonical(page_manifest(batch)).decode()
    expected = [dict(asdict(r), batch_id=identifier, captured_at=batch.captured_at,
                     evidence_json=manifest if i == 0 else None) for i, r in enumerate(ordered)]
    query(INSERT, [canonical(expected).decode()])
    # Paging caps response size and includes a sentinel read for exact cardinality.
    for offset in (*range(0, len(expected), READ_PAGE), len(expected)):
        observed = query(READBACK, [identifier, offset])
        want = expected[offset:offset + READ_PAGE]
        require(isinstance(observed, list) and len(want) == len(observed)
                and all(isinstance(row, dict) and row.keys() == ref.keys()
                        and all(type(row[k]) is type(v) and row[k] == v for k, v in ref.items())
                        for row, ref in zip(observed, want)), 'D1 readback mismatch')
    return identifier


def private_read(path, maximum):
    # Open without following a symlink; check ownership/type on the open descriptor.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_mode & 0o077 == 0,
                'file must be protected (owned regular file, no group/other access)')
        raw = stream.read(maximum + 1)
    require(0 < len(raw) <= maximum, 'protected file is empty or oversized')
    return raw


def read_env(path, keys):
    values = {}
    try:
        for line in private_read(path, 65_536).decode().splitlines():
            match = re.fullmatch(r'\s*(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*=\s*(.*)', line)
            if match and match[1] in keys:
                require(match[1] not in values, 'duplicate Cloudflare config field')
                parts = shlex.split(match[2], comments=True)
                require(len(parts) == 1 and re.fullmatch(r'[!-~]+', parts[0]), 'invalid Cloudflare config field')
                values[match[1]] = parts[0]
    except CollectionError:
        raise
    except (OSError, ValueError) as exc:
        raise CollectionError('cannot read protected Cloudflare config') from exc
    require(values.keys() == keys, 'required Cloudflare config field missing')
    return values


def load_d1(budget, get=transport, *, account=None, env=None, wrangler=ROOT / 'wrangler.toml',
            global_env=CREDENTIALS / 'cloudflare-global.env', pages_env=CREDENTIALS / 'cloudflare-pages.env',
            on_insert=None):
    if account is None:
        account = (os.environ if env is None else env).get('CLOUDFLARE_ACCOUNT_ID')
    if account is None:
        account = read_env(pages_env, {'CLOUDFLARE_ACCOUNT_ID'})['CLOUDFLARE_ACCOUNT_ID']
    require(isinstance(account, str) and re.fullmatch(r'[0-9a-fA-F]{32}', account), 'invalid Cloudflare account ID')
    try:
        with wrangler.open('rb') as stream:
            config = tomllib.load(stream)
    except (OSError, ValueError) as exc:
        raise CollectionError('cannot read wrangler.toml') from exc
    bindings = config.get('d1_databases')
    if not isinstance(bindings, list):
        raise CollectionError('missing D1 bindings in wrangler.toml')
    matches = [b for b in bindings if isinstance(b, dict) and b.get('binding') == 'DB']
    require(len(matches) == 1 and matches[0].get('database_name') == 'etf-compass-auth', 'wrong or ambiguous D1 binding DB')
    db_id = matches[0].get('database_id')
    require(isinstance(db_id, str) and re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', db_id),
            'invalid D1 database ID')
    auth = read_env(global_env, {'CLOUDFLARE_API_KEY', 'CLOUDFLARE_EMAIL'})
    endpoint = f'https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{db_id}/query'

    def query(sql, params):
        wire = canonical(dict(sql=sql, params=params))
        require(len(wire) <= MAX_D1_BYTES, 'D1 request exceeds size limit')
        req = Request(endpoint, data=wire, method='POST', headers={'Content-Type': 'application/json',
                      'X-Auth-Key': auth['CLOUDFLARE_API_KEY'], 'X-Auth-Email': auth['CLOUDFLARE_EMAIL']})
        result = strict_json(fetch(req, budget, get, on_send=on_insert if sql == INSERT else None))
        require(isinstance(result, dict) and result.get('success') is True and result.get('errors') == [],
                'D1 query failed')
        statements = result.get('result')
        if not (isinstance(statements, list) and len(statements) == 1 and isinstance(statements[0], dict)
                and statements[0].get('success') is True):
            raise CollectionError('D1 statement failed')
        rows = statements[0].get('results')
        require(isinstance(rows, list), 'D1 missing results')
        return rows

    return query


def save_batch(batch, errors, path):
    require(batch.rows, 'cannot freeze an empty batch')
    pages = [dict(meta, body=base64.b64encode(p.raw).decode('ascii'))
             for p, meta in zip(batch.evidence, page_manifest(batch))]
    frozen = dict(version=1, batch_id=batch_id(batch), captured_at=batch.captured_at, requested=batch.requested,
                  sse_only=batch.sse_only, failures=errors, pages=pages)
    raw = canonical(frozen)
    require(len(raw) <= MAX_FROZEN, 'frozen batch too large')
    parent = path.parent.stat()
    require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.geteuid() and parent.st_mode & 0o077 == 0,
            'frozen batch directory must be private (0700)')
    # Publish a complete file without clobbering a previous capture.
    fd, temporary = tempfile.mkstemp(prefix='.share-batch-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    except FileExistsError as exc:
        raise CollectionError('frozen batch file already exists') from exc
    finally:
        os.unlink(temporary)


def replay_batch(path, budget):
    frozen = strict_json(private_read(path, MAX_FROZEN))
    require(isinstance(frozen, dict) and type(frozen.get('version')) is int and frozen['version'] == 1
            and type(frozen.get('sse_only')) is bool and isinstance(frozen.get('pages'), list)
            and isinstance(frozen.get('failures'), dict), 'invalid frozen batch envelope')
    captured = frozen.get('captured_at')
    if not (isinstance(captured, str) and re.fullmatch(
            r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}\+08:00', captured)):
        raise CollectionError('invalid frozen capture time')
    try:
        now = datetime.fromisoformat(captured)
    except ValueError as exc:
        raise CollectionError('invalid frozen capture time') from exc
    failures = frozen['failures']
    require(failures.keys() <= {'SSE', 'SZSE'} and all(isinstance(v, str) and len(v) <= 4000 for v in failures.values()),
            'invalid frozen source failures')
    pages = {}
    for item in frozen['pages']:
        require(isinstance(item, dict) and isinstance(item.get('url'), str) and isinstance(item.get('body'), str)
                and isinstance(item.get('source'), str) and type(item.get('number')) is int,
                'invalid frozen evidence page')
        try:
            payload = base64.b64decode(item['body'], validate=True)
        except (ValueError, binascii.Error) as exc:
            raise CollectionError('invalid frozen evidence encoding') from exc
        page = Page(item['source'], item['number'], item['url'], payload)
        require(page.sha256 == item.get('sha256'), 'frozen evidence digest mismatch')
        require(page.url not in pages, 'duplicate frozen evidence URL')
        pages[page.url] = page

    used = []
    def replay(request, timeout):
        page = pages.get(request.full_url)
        if page is None:
            raise CollectionError('frozen evidence missing for requested page')
        used.append(page)
        return page.url, page.raw

    batch, read_errors = collect(now, budget, replay, requested=frozen.get('requested'), sse_only=frozen['sse_only'])
    require(batch.rows and set(failures) == set(read_errors)
            and {page.source for page in used}.isdisjoint(failures)
            and tuple(pages.values()) == tuple(used) == batch.evidence, 'frozen evidence does not match successful sources')
    require(batch_id(batch) == frozen.get('batch_id'), 'frozen batch digest mismatch')
    return batch, failures


def main(argv=None, *, now=None, get=transport):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--date', help='Exact YYYY-MM-DD shares date; default: latest due exchange session')
    parser.add_argument('--sse-only', action='store_true', help='Skip SZSE, e.g. for SSE historical backfill')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='Collect and validate without D1 (default)')
    mode.add_argument('--apply', action='store_true', help='Append validated rows to D1')
    parser.add_argument('--account-id', help='Override CLOUDFLARE_ACCOUNT_ID and protected Pages config')
    parser.add_argument('--save-batch', type=Path, help='Freeze validated public responses to a new private scratch file')
    parser.add_argument('--replay', type=Path, help='Revalidate a frozen batch offline before optional D1 apply')
    args = parser.parse_args(argv)
    if args.replay and (args.date is not None or args.sse_only or args.save_batch):
        parser.error('--replay supplies its own date, scope and evidence; omit --date, --sse-only and --save-batch')
    budget = Budget()
    collection_budget = budget.before_reserve(ARCHIVE_RESERVE_SECONDS) if args.apply else budget
    report: dict[str, Any] = {'write': 'not_attempted' if args.apply else 'dry_run'}
    try:
        if args.replay:
            batch, failures = replay_batch(args.replay, collection_budget)
        else:
            batch, failures = collect(datetime.now(CN) if now is None else now, collection_budget, get,
                                      requested=args.date, sse_only=args.sse_only)
        scope = member_scope(batch.captured_at[:10])
        report.update(captured_at=batch.captured_at, expected_date=batch.expected_date,
                      batch_id=batch_id(batch) if batch.rows else None, sources={})
        for source in ('SSE',) if batch.sse_only else ('SSE', 'SZSE'):
            rows = [r for r in batch.rows if r.source == source]
            expected = len(scope[source])
            if source in failures:
                report['sources'][source] = dict(result='FAIL', expected=expected, accepted=0, error=failures[source])
            else:
                first = rows[0]
                report['sources'][source] = dict(result='OK', expected=expected, accepted=len(rows),
                                                 actual_date=first.actual_date, report_date=first.report_date,
                                                 status=first.status, confirmation_window=first.confirmation_window,
                                                 notice_verified=bool(first.notice_verified), pages=len(batch.pages[source]))
        if args.save_batch and batch.rows:
            save_batch(batch, failures, args.save_batch)
        if args.apply and batch.rows:
            def insert_sent():
                report['write'] = 'unverified'

            query = load_d1(budget, get, account=args.account_id, on_insert=insert_sent)
            archive(batch, query)
            budget.remaining()
            report['write'] = 'verified'
        report['result'] = 'FAIL' if failures else 'OK'
    except (CollectionError, OSError) as exc:
        report['result'] = 'FAIL'
        report['error'] = str(exc) if isinstance(exc, CollectionError) else 'local file operation failed'
        if report['write'] == 'unverified':
            report['error'] += '; write outcome unverified; replay the same frozen batch'
    print(json.dumps(report, ensure_ascii=False, sort_keys=True), flush=True)
    return 0 if report['result'] == 'OK' else 1


if __name__ == '__main__':
    sys.exit(main())
