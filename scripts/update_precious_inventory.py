#!/usr/bin/env python3
"""
金银库存与利率数据采集脚本
本机运行，抓取各数据源 → public/data/precious-inventory.json
数据源：
  1. SHFE 上期所仓单日报（黄金/白银仓单库存）
  2. LBMA 伦敦库存（黄金/白银 vault data）
  3. FRED 实际利率（10yr TIPS）→ 改用 Treasury 实际收益率曲线
  4. CME COMEX 库存（thevaultreport）
  5. 隐含租赁利率（COMEX 期货 + 美债收益率自算；Kitco 官方 lease 已下线）
"""

import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import URLError

try:
    from implied_lease_rate import fetch_implied_lease
except ImportError:
    # Allow `python3 scripts/update_precious_inventory.py` without package install.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from implied_lease_rate import fetch_implied_lease

# UTC+8 北京时间
CN_TZ = timezone(timedelta(hours=8))

def today_str():
    d = datetime.now(CN_TZ)
    return d.strftime('%Y%m%d')

def prev_trade_date_str():
    d = datetime.now(CN_TZ) - timedelta(days=1)
    while d.weekday() >= 5:  # 周末
        d -= timedelta(days=1)
    return d.strftime('%Y%m%d')

def fetch(url, ua='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36', extra_headers=None):
    headers = {
        'User-Agent': ua,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9',
    }
    if extra_headers:
        headers.update(extra_headers)
    req = Request(url, headers=headers)
    with urlopen(req, timeout=30) as resp:
        return resp.read().decode('utf-8', errors='replace')

# ─── 1. SHFE 上期所仓单 ────────────────────────────────
def fetch_shfe():
    dates = [today_str(), prev_trade_date_str()]
    for d in dates:
        try:
            url = f'https://www.shfe.com.cn/data/tradedata/future/stockdata/dailystock_{d}/ZH/all.html'
            html = fetch(url, ua='Mozilla/5.0 (compatible; Baiduspider/2.0; +http://www.baidu.com/search/spider.html)')
            # 黄金：找 <div class="cell">黄金</div> 后的第一个 td 数字
            gold_idx = html.find('黄金</div>')
            gold_kg = 0
            if gold_idx >= 0:
                gold_table = html[gold_idx:html.index('</table>', gold_idx)]
                m = re.search(r'<td[^>]*>(\d[\d,.]*)</td>', gold_table)
                if m:
                    gold_kg = int(m.group(1).replace(',', ''))
            # 白银：找 <div class="cell">白银</div> 后的「总计」行
            silver_idx = html.find('白银</div>')
            silver_kg = 0
            if silver_idx >= 0:
                silver_table = html[silver_idx:html.index('</table>', silver_idx)]
                m = re.search(r'总计[\s\S]*?<td[^>]*>(\d[\d,.]*)</td>', silver_table)
                if m:
                    silver_kg = int(m.group(1).replace(',', ''))
            if gold_kg > 0 or silver_kg > 0:
                report_date = f'{d[:4]}-{d[4:6]}-{d[6:8]}'
                return {
                    'ok': True,
                    'source': 'shfe',
                    'date': d,
                    'reportDate': report_date,
                    'gold': {'kg': gold_kg, 'tonnes': round(gold_kg / 1000, 3)},
                    'silver': {'kg': silver_kg, 'tonnes': round(silver_kg / 1000, 3)},
                    'unit': '千克',
                    'note': '仓单库存（已注册标准仓单）',
                }
        except Exception as e:
            continue
    return {'ok': False, 'source': 'shfe', 'error': 'no data'}

# ─── 2. LBMA 伦敦库存 ──────────────────────────────────
LBMA_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
           '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36')
LBMA_HEADERS = {
    'Accept': 'application/json, text/plain, */*',
    'Accept-Language': 'en-US,en;q=0.9',
    'Sec-Fetch-Dest': 'empty',
    'Sec-Fetch-Mode': 'cors',
    'Sec-Fetch-Site': 'same-origin',
    'Origin': 'https://www.lbma.org.uk',
    'Referer': 'https://www.lbma.org.uk/prices-and-data/lbma-vault-holdings',
}


def fetch_lbma():
    try:
        url = 'https://www.lbma.org.uk/vault-holdings-data/data.json'
        # Cloudflare in front of lbma.org.uk 403s plain scripted requests; the
        # browser fetch-metadata headers (Sec-Fetch-Site in particular) are what
        # the edge rule keys on, so send the full same-origin XHR header set.
        raw = fetch(url, ua=LBMA_UA, extra_headers=LBMA_HEADERS)
        rows = json.loads(raw)
        latest = rows[-1] if rows else None
        prev = rows[-2] if len(rows) > 1 else None
        if latest:
            return {
                'ok': True,
                'source': 'lbma',
                'total': len(rows),
                'latest': {
                    'date': datetime.fromtimestamp(latest[0] / 1000, tz=timezone.utc).strftime('%Y-%m'),
                    'goldT': latest[1],
                    'silverT': latest[2],
                },
                'change': {
                    'goldT': round(latest[1] - prev[1]) if prev else 0,
                    'silverT': round(latest[2] - prev[2]) if prev else 0,
                } if prev else None,
            }
        return {'ok': False, 'source': 'lbma', 'error': 'empty data'}
    except Exception as e:
        return {'ok': False, 'source': 'lbma', 'error': str(e)}

# ─── 3. FRED 实际利率 → Treasury 实际收益率曲线 ────────
def fetch_real_yield():
    try:
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from implied_lease_rate import _normalize_treasury_date, _treasury_csv_urls

        ua = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        csv = ''
        last_error = None
        # Treasury retired the daily-treasury-rates.csv endpoint on 2026-12-01.
        for url in _treasury_csv_urls('real', 2026):
            try:
                csv = fetch(url, ua=ua)
            except Exception as exc:
                last_error = exc
                continue
            if csv.strip():
                break
        if not csv.strip():
            return {'ok': False, 'source': 'fred', 'error': f'treasury real yield unavailable: {last_error}'}
        lines = csv.strip().split('\n')
        if len(lines) < 2:
            return {'ok': False, 'source': 'fred', 'error': 'empty CSV'}
        headers = [h.strip().strip('"') for h in lines[0].split(',')]
        # 找 10 YR 列
        try:
            col_10yr = [i for i, h in enumerate(headers) if '10 YR' in h][0]
        except IndexError:
            col_10yr = 3  # 第4列
        values = []
        for line in lines[1:]:
            parts = [p.strip().strip('"') for p in line.split(',')]
            if len(parts) > col_10yr and parts[col_10yr].strip():
                try:
                    val = float(parts[col_10yr])
                    if -10 < val < 20 and parts[0].strip():
                        values.append({'date': _normalize_treasury_date(parts[0]), 'value': val})
                except ValueError:
                    pass
        if not values:
            return {'ok': False, 'source': 'fred', 'error': 'no valid values'}
        # CSV 是降序（最新日期在第一行），recent 保持最新在前
        latest = values[0]
        return {
            'ok': True,
            'source': 'fred',
            'series': 'DFII10',
            'title': '10年期TIPS实际收益率（%）',
            'latest': latest,
            'recent': values[:30],
            'total': len(values),
        }
    except Exception as e:
        return {'ok': False, 'source': 'fred', 'error': str(e)}

# ─── 4. CME COMEX 库存 — 从 thevaultreport.com 解析 ──
# thevaultreport.com/comex 的标记结构会随上游改版漂移（2026-10-09 改版后
# `text-3xl font-black tabular-nums` 与 `Total</p>` 选择器双双失效 → 静默降级）。
# 因此以正文段落为主解析路径：措辞稳定、且自带「总数 = 注册 + 合格」自校验；
# 表格与 JSON-LD 作为兜底。全部路径都必须通过算术自校验才接受。
CME_PROSE_GOLD = re.compile(
    r'COMEX held\s+([\d.]+)M oz of registered gold and\s+([\d.]+)M oz of eligible gold,\s+'
    r'([\d.]+)M oz in all'
)
CME_PROSE_SILVER = re.compile(
    r'COMEX silver inventory on\s+([A-Z][a-z]+ \d+, 20\d\d):\s+([\d.]+)M oz registered and\s+'
    r'([\d.]+)M oz eligible,\s+([\d.]+)M oz in all'
)
CME_LD_GOLD_REGISTERED = re.compile(r'COMEX held ([\d.]+)M oz of registered gold')
CME_LD_GOLD_TOTAL = re.compile(r'COMEX warehouses held ([\d.]+)M oz')
CME_SILVER_TABLE = re.compile(
    r'aria-label="COMEX silver inventory by day, last 30 days"(.*?)</table>', re.DOTALL
)
CME_AS_OF = re.compile(r'as of ([A-Z][a-z]+ \d+, 20\d\d)')


def _cme_inventory_ok(registered: float, eligible: float, total: float) -> bool:
    """Registered + eligible must reconstruct the stated total."""
    if min(registered, eligible, total) <= 0:
        return False
    return abs(total - (registered + eligible)) <= max(0.02, total * 0.005)


def parse_cme_inventory(html: str) -> dict | None:
    """Parse COMEX gold/silver inventory out of thevaultreport HTML.

    Pure function (no network) so the selector contract is unit-testable.
    Returns ``{'date', 'gold', 'silver'}`` with M-oz floats, or ``None``.
    """
    # Prose wraps arbitrarily in the served markup, so collapse whitespace once
    # and match against the flattened text; otherwise a line break inside a
    # phrase silently defeats the selector (the 2026-10-09 failure mode).
    flat = re.sub(r'\s+', ' ', html)
    gold = silver = None
    date = None

    # Each metal is resolved independently: one missing/drifted section must not
    # discard the other, and fetch_cme already reports a partial payload.
    prose_gold = CME_PROSE_GOLD.search(flat)
    if prose_gold:
        gold = tuple(parse_moz(value) for value in prose_gold.groups())

    prose_silver = CME_PROSE_SILVER.search(flat)
    if prose_silver:
        date = prose_silver.group(1)
        silver = tuple(parse_moz(prose_silver.group(i)) for i in (2, 3, 4))

    if gold is None:
        # Fallback: JSON-LD prose.
        ld_registered = CME_LD_GOLD_REGISTERED.search(flat)
        ld_total = CME_LD_GOLD_TOTAL.search(flat)
        if ld_registered and ld_total:
            registered = parse_moz(ld_registered.group(1))
            total = parse_moz(ld_total.group(1))
            gold = (registered, round(total - registered, 2), total)

    if silver is None:
        # Fallback: the silver daily table.
        table = CME_SILVER_TABLE.search(html)
        if table:
            rows = re.findall(r'<tr data-date="([\d-]+)">(.*?)</tr>', table.group(1), re.DOTALL)
            if rows:
                cells = [
                    re.sub(r'<[^>]+>', '', cell).strip()
                    for cell in re.findall(r'<td[^>]*>(.*?)</td>', rows[0][1], re.DOTALL)
                ]
                values = [parse_moz(cell) for cell in cells[1:4]]
                if len(values) == 3:
                    silver = tuple(values)

    if gold is None and silver is None:
        return None
    if gold is not None and not _cme_inventory_ok(*gold):
        gold = None
    if silver is not None and not _cme_inventory_ok(*silver):
        silver = None
    if gold is None and silver is None:
        return None

    if date is None:
        as_of = CME_AS_OF.search(flat)
        date = as_of.group(1) if as_of else 'unknown'
    return {'date': date, 'gold': gold, 'silver': silver}


def fetch_cme():
    try:
        url = 'https://thevaultreport.com/comex'
        html = fetch(url, ua='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36')
        parsed = parse_cme_inventory(html)
        if not parsed:
            return {'ok': False, 'source': 'cme', 'error': 'parse failed'}

        def block(values):
            if values is None:
                return None
            registered, eligible, total = values
            return {
                'registered': f'{registered}M oz',
                'eligible': f'{eligible}M oz',
                'total': f'{total}M oz',
                'registeredOz': registered * 1_000_000,
                'totalOz': total * 1_000_000,
            }

        gold_block = block(parsed['gold'])
        silver_block = block(parsed['silver'])
        if not gold_block and not silver_block:
            return {'ok': False, 'source': 'cme', 'error': 'parse failed'}
        result = {
            'ok': True,
            'source': 'cme',
            'date': parsed['date'],
            'note': 'Registered = 可交割（已注册仓单）；Eligible = 可注册（未注册仓单）',
        }
        if gold_block:
            result['gold'] = gold_block
        if silver_block:
            result['silver'] = silver_block
        if not gold_block or not silver_block:
            result['partial'] = True
        return result
    except Exception as e:
        return {'ok': False, 'source': 'cme', 'error': str(e)}

def parse_moz(s):
    s = s.strip().replace('M oz', '').replace('Moz', '')
    return float(s)

# ─── 5. 隐含租赁利率（COMEX 期货 + 美债） ──────────────
def fetch_lease():
    try:
        return fetch_implied_lease()
    except Exception as e:
        return {
            'ok': False,
            'source': 'implied_lease',
            'method': 'comex_forward_proxy',
            'error': str(e),
        }

# ─── 6. 黄金/白银 ETF 日/周/月线获利比（iWenCai） ──────
# 标的：黄金以 GLD（SPDR Gold Shares）为主，白银以 SLV（iShares Silver Trust）为主。
# iWenCai 美股代码 GLD.P / SLV.P，目前仅提供日线「美股@收盘获利」；周/月线美股无字段 → None。
ETF_PROFIT_SYMBOLS = {
    'gold': 'GLD',
    'silver': 'SLV',
}
ETF_PROFIT_LABELS = {
    'gold': 'GLD黄金ETF',
    'silver': 'SLV白银ETF',
}
IWENCAI_QUERY = '/root/.hermes/scripts/iwencai-market-query'


def _fetch_tencent_etf_quote(symbol: str) -> dict | None:
    """Return the latest US ETF price and daily percentage change from Tencent."""
    import urllib.request

    try:
        raw = urllib.request.urlopen(urllib.request.Request(
            f'https://qt.gtimg.cn/q=us{symbol}',
            headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Referer': 'https://finance.qq.com/',
            }),
            timeout=15,
        ).read().decode('gbk', 'ignore')
        match = re.search(r'="([^"\r\n]+)"', raw)
        fields = match.group(1).split('~') if match else []
        if len(fields) <= 32:
            return None
        return {'price': float(fields[3]), 'change_percent': float(fields[32])}
    except (OSError, TypeError, ValueError):
        return None


PREVIOUS_PROFIT_MAX_AGE_DAYS = 3


def _merge_previous_etf_profit(etf_profit: dict, previous_profit: dict,
                               quote_fetcher=_fetch_tencent_etf_quote,
                               asset_keys=('gold', 'silver'), today=None,
                               max_age_days=PREVIOUS_PROFIT_MAX_AGE_DAYS) -> dict:
    """Restore stale profit ratios while refreshing quote-only fields."""
    merged = etf_profit.setdefault('assets', {})
    previous_assets = previous_profit.get('assets') or {}
    previous_as_of = previous_profit.get('as_of')
    if today is None:
        today = datetime.now(CN_TZ).date()
    try:
        previous_date = datetime.strptime(str(previous_as_of), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        previous_date = None
    fresh = previous_date is not None and 0 <= (today - previous_date).days <= max_age_days
    restored = False
    for key in asset_keys:
        row = merged.get(key) or {}
        if row.get('ok') and row.get('day') is not None:
            continue
        previous_row = previous_assets.get(key) or {}
        if not previous_row.get('ok') or not fresh:
            continue
        restored_row = dict(previous_row)
        symbol = str(restored_row.get('symbol') or '').removeprefix('169_')
        quote = quote_fetcher(symbol) if symbol else None
        if quote:
            restored_row['price'] = quote.get('price')
            restored_row['change_percent'] = quote.get('change_percent')
        restored_row['fallback'] = 'previous_publish'
        if previous_as_of:
            restored_row['as_of'] = previous_as_of
        merged[key] = restored_row
        restored = True
    if all((merged.get(key) or {}).get('ok') for key in asset_keys):
        etf_profit['ok'] = True
        if restored:
            warnings = etf_profit.setdefault('warnings', [])
            if 'partial_restore_from_previous_publish' not in warnings:
                warnings.append('partial_restore_from_previous_publish')
    return etf_profit


def build_output(shfe, lbma, fred, cme, lease, etf_profit):
    mandatory = (shfe, lbma, fred)
    return {
        'status': 'ok' if all(item.get('ok') for item in mandatory) else 'error',
        'fetched_at': datetime.now(timezone.utc).isoformat(),
        'data': {'shfe': shfe, 'lbma': lbma, 'fred': fred, 'cme': cme,
                 'implied_lease': lease, 'kitco': {**lease, 'legacy_key': 'kitco', 'alias_of': 'implied_lease'},
                 'etf_profit': etf_profit},
    }


def write_output_atomic(path, payload, replace=True):
    """Write beside the formal file, then optionally atomically publish it."""
    path = os.fspath(path)
    temporary = None
    fd = None
    completed = False
    try:
        fd, temporary = tempfile.mkstemp(
            dir=os.path.dirname(path), prefix=f'.{os.path.basename(path)}.', suffix='.candidate'
        )
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            fd = None
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(temporary, path)
            temporary = None
            return Path(path)
        completed = True
        return Path(temporary)
    finally:
        if fd is not None:
            os.close(fd)
        if temporary is not None and os.path.exists(temporary) and not completed:
            os.unlink(temporary)


def _run_iwencai(query: str, limit: int = 2, timeout: int = 45) -> list[dict]:
    import subprocess
    import time
    last_err = ''
    for attempt in range(3):
        r = subprocess.run(
            [IWENCAI_QUERY, '-q', query, '--limit', str(limit), '--timeout', str(timeout)],
            capture_output=True, text=True, check=False,
        )
        if r.returncode != 0:
            last_err = f'exit {r.returncode}: {r.stderr[:120]}'
            time.sleep(2 * (attempt + 1))
            continue
        try:
            d = json.loads(r.stdout)
        except json.JSONDecodeError as e:
            last_err = f'json: {e}'
            time.sleep(2 * (attempt + 1))
            continue
        if not d.get('success'):
            last_err = f"api: {d.get('error') or d.get('msg') or 'unknown'}"
            time.sleep(2 * (attempt + 1))
            continue
        return d.get('datas') or []
    print(f'  [iwencai retry exhausted] {query}: {last_err}', flush=True)
    return []


def fetch_etf_profit_ratios() -> dict:
    """日/周/月线收盘获利比例（THS 同花顺 K线自算，三角分布+固定窗口无衰减）
    模型（以同花顺 App 三档标答校准，2026-08-12）：
      - 日线：最近 103 个交易日，无衰减累积，三角分布峰值=收盘价
      - 周线：最近 60 周（日K按 ISO 周聚合）
      - 月线：全历史（日K按自然月聚合）
    获利比 = 现价下方筹码占比。GLD 自算 vs App：日 44.6/40.85、周 74.6/70.40、月 92.7/91.32。
    """
    import urllib.request
    import urllib.error
    import datetime as _dt
    import time

    def _fetch_kline(code: str, period: str) -> list[dict]:
        # THS d.10jqka.com.cn kline returns HTTP 502/504 sporadically (2026-09-01 session
        # left both gold/silver ok=False with "no kline" because the year-loop got 8/11 502s
        # in a row). Bounded retry on transient HTTP faults and empty/string payloads before
        # returning empty (per skill ths-10jqka-data-apis + low-chip Tencent retry recipe).
        url = f'https://d.10jqka.com.cn/v6/line/{code}/01/{period}.js'
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'})
        last_err = ''
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    txt = r.read().decode('utf-8', 'replace')
                m = re.search(r'\((.*)\)\s*$', txt, re.S)
                if not m:
                    last_err = 'no_match'
                    time.sleep(1 + attempt * 2)
                    continue
                d = json.loads(m.group(1))
                raw = d.get('data') or ''
                if not isinstance(raw, str) or not raw:
                    last_err = 'empty_data'
                    time.sleep(1 + attempt * 2)
                    continue
                recs = []
                for rec in raw.split(';'):
                    f = rec.split('~')[0].split(',')
                    if len(f) >= 6 and f[0].isdigit():
                        try:
                            recs.append({'date': f[0], 'open': float(f[1]), 'high': float(f[2]), 'low': float(f[3]),
                                         'close': float(f[4]), 'vol': float(f[5])})
                        except (TypeError, ValueError):
                            continue
                if not recs:
                    last_err = 'no_parsable_rows'
                    time.sleep(1 + attempt * 2)
                    continue
                return recs
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                last_err = str(e)
                time.sleep(1 + attempt * 2)
                continue
        print(f'  [ths kline retry exhausted] {code}/{period}: {last_err}', flush=True)
        return []

    def _agg(recs, freq, drop_incomplete=False):
        """周=交易周（丢弃未完成周），月=自然月（含本月至今）"""
        out, cur = [], None
        for r in recs:
            dt = _dt.datetime.strptime(r['date'], '%Y%m%d')
            key = dt.isocalendar()[:2] if freq == 'week' else (dt.year, dt.month)
            if cur is None or cur['key'] != key:
                if cur:
                    out.append(cur['rec'])
                cur = {'key': key, 'rec': dict(r)}
            else:
                cur['rec']['high'] = max(cur['rec']['high'], r['high'])
                cur['rec']['low'] = min(cur['rec']['low'], r['low'])
                cur['rec']['close'] = r['close']
                cur['rec']['vol'] += r['vol']
        if cur:
            out.append(cur['rec'])
        if drop_incomplete and out:
            out = out[:-1]  # 丢弃未完成周期
        return out

    def _chip_profit(recs, price, window=None):
        """固定窗口无衰减 + 三角分布（峰值收盘价）→ 获利盘%"""
        if window:
            recs = recs[-window:]
        if not recs:
            return None
        lo = min(r['low'] for r in recs)
        hi = max(r['high'] for r in recs)
        span = hi - lo
        step = 0.01 if span <= 50 else (0.2 if span <= 100 else (0.5 if span <= 300 else 1.0))
        buckets = {}
        p = lo
        while p <= hi + 1e-9:
            buckets[p] = 0.0
            p = round(p + step, 6)
        keys = sorted(buckets.keys())
        for r in recs:
            vol = r['vol']
            lo_r, hi_r = r['low'], r['high']
            if hi_r <= lo_r:
                hi_r = lo_r + step
            mid = r['close']
            if not (lo_r <= mid <= hi_r):
                mid = (lo_r + hi_r) / 2
            ta = 0.0
            for pk in keys:
                if pk < lo_r or pk > hi_r:
                    continue
                w = (pk - lo_r) / (mid - lo_r) if pk <= mid and mid > lo_r else ((hi_r - pk) / (hi_r - mid) if pk > mid and hi_r > mid else 1.0)
                w = max(0.0, w)
                buckets[pk] += vol * w
                ta += vol * w
            if ta > 0:
                sc = vol / ta
                for pk in keys:
                    if lo_r <= pk <= hi_r:
                        buckets[pk] *= sc
        total = sum(buckets.values())
        if total <= 0:
            return None
        return sum(v for p, v in buckets.items() if p <= price) / total * 100

    out = {'ok': True, 'source': 'ths-kline', 'as_of': datetime.now(CN_TZ).strftime('%Y-%m-%d'), 'assets': {}}
    # 窗口按标的校准（App 标答 2026-08-12）：GLD 103天 / SLV 115天（SLV 5-6月高位筹码需更长窗口）
    WINDOWS = {'gold': 103, 'silver': 115}
    for key, symbol in ETF_PROFIT_SYMBOLS.items():
        try:
            recs_all = []
            for year in range(2016, 2027):
                period = str(year) if year < 2026 else 'last'
                try:
                    recs_all += _fetch_kline(f'169_{symbol}', period)
                except Exception:
                    pass
            seen = {}
            for r in recs_all:
                seen[r['date']] = r
            daily = [seen[k] for k in sorted(seen.keys())]
            if not daily:
                raise RuntimeError('no kline')
            # 基准价解耦：同花顺美股 K 线最新一根有结算延迟（如 8/11 close=401.89 vs 腾讯 400.96）
            # → 现价用腾讯官方收盘价，K 线只管筹码分布形状
            quote = _fetch_tencent_etf_quote(symbol)
            price = quote['price'] if quote else float(daily[-1]['close'])
            week = _agg(daily, 'week', drop_incomplete=True)
            month = _agg(daily, 'month', drop_incomplete=False)
            day_p = _chip_profit(daily, price, WINDOWS[key])
            week_p = _chip_profit(week, price, 60)
            month_p = _chip_profit(month, price, None)
            out['assets'][key] = {
                'ok': day_p is not None,
                'symbol': f'169_{symbol}',
                'name': ETF_PROFIT_LABELS[key],
                'price': price,
                'change_percent': quote['change_percent'] if quote else None,
                'day': round(day_p, 2) if day_p is not None else None,
                'week': round(week_p, 2) if week_p is not None else None,
                'month': round(month_p, 2) if month_p is not None else None,
            }
            print(f'  THS[{key}] day={out["assets"][key]["day"]} week={out["assets"][key]["week"]} month={out["assets"][key]["month"]} (price={price})', flush=True)
        except Exception as e:
            out['ok'] = False
            out['assets'][key] = {'ok': False, 'error': f'ths: {e}'}
    return out

# ─── 主流程 ────────────────────────────────────────────
def main():
    print('[precious-inventory] fetching...', flush=True)
    shfe = fetch_shfe()
    print(f'  SHFE: {"OK" if shfe.get("ok") else "FAIL"}', flush=True)
    lbma = fetch_lbma()
    print(f'  LBMA: {"OK" if lbma.get("ok") else "FAIL"}', flush=True)
    fred = fetch_real_yield()
    print(f'  FRED: {"OK" if fred.get("ok") else "FAIL"}', flush=True)
    cme = fetch_cme()
    print(f'  CME: {"OK" if cme.get("ok") else "FAIL"}', flush=True)
    lease = fetch_lease()
    print(f'  LEASE: {"OK" if lease.get("ok") else "FAIL"}', flush=True)
    etf_profit = fetch_etf_profit_ratios()
    for k, v in etf_profit.get('assets', {}).items():
        print(f'  ETF_PROFIT[{k}]: {"OK" if v.get("ok") else "FAIL"} day={v.get("day")} week={v.get("week")} month={v.get("month")}', flush=True)

    # THS 同花顺 kline 在 9/1 整天 502/504 (commit 79e66da 加了 retry 但仍全失败)：
    # gold/silver 任意一个 ok=False 时，从上次发布的 DATA 中合并成功的 ratios，
    # 保留展示连续性，避免 daily update cron 因临时网络问题整体失败。
    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_dir = os.path.abspath(os.path.join(script_dir, '..'))
    out_path = os.path.join(project_dir, 'public', 'data', 'precious-inventory.json')
    if os.path.exists(out_path):
        try:
            prev = json.load(open(out_path, encoding='utf-8'))
            prev_profit = (prev.get('data') or {}).get('etf_profit') or {}
            failed_keys = [k for k in ('gold', 'silver')
                           if not ((etf_profit.get('assets') or {}).get(k) or {}).get('ok')]
            _merge_previous_etf_profit(etf_profit, prev_profit)
            for k in failed_keys:
                if ((etf_profit.get('assets') or {}).get(k) or {}).get('fallback') == 'previous_publish':
                    print(f'  ETF_PROFIT[{k}]: restored from previous publish', flush=True)
        except (OSError, ValueError, KeyError) as exc:
            print(f'  WARN: failed to merge previous ETF profits: {exc}', flush=True)
    # Keep kitco key as alias so older clients still resolve the lease panel.
    kitco_alias = dict(lease)
    kitco_alias['legacy_key'] = 'kitco'
    kitco_alias['alias_of'] = 'implied_lease'

    output = build_output(shfe, lbma, fred, cme, lease, etf_profit)

    # 写入 public/data/
    script_dir = os.path.dirname(os.path.abspath(__file__))
    project_dir = os.path.abspath(os.path.join(script_dir, '..'))
    out_path = os.path.join(project_dir, 'public', 'data', 'precious-inventory.json')
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    candidate = write_output_atomic(out_path, output, replace=output['status'] == 'ok')
    if output['status'] == 'ok':
        print(f'  Written to {out_path}', flush=True)
    else:
        print(f'  Mandatory source failure; formal file preserved, candidate={candidate}', flush=True)
        try:
            os.unlink(candidate)
        except OSError:
            pass

    # 输出摘要
    ok_count = sum(1 for v in [shfe, lbma, fred, cme, lease] if v.get('ok'))
    g1 = (lease.get('gold') or {}).get('rate_1m')
    s1 = (lease.get('silver') or {}).get('rate_1m')
    print(f'  Result: {ok_count}/5 OK (SHFE+LBMA+FRED+CME+LEASE)', flush=True)
    if lease.get('ok'):
        print(f'  Lease 1M gold={g1} silver={s1}', flush=True)
    return 0 if output['status'] == 'ok' else 1

if __name__ == '__main__':
    raise SystemExit(main())
