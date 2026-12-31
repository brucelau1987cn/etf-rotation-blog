import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def test_rolling_subnav_has_insights_after_four_markets():
    text = (ROOT / "src/components/RollingSubnav.astro").read_text(encoding="utf-8")
    labels = ["A股滚动", "期货滚动", "港股滚动", "美股滚动", "详细解读"]
    assert [text.index(x) for x in labels] == sorted(text.index(x) for x in labels)
    assert "'/rolling/insights/'" in text


def test_previous_2026_12_15_report_preserved():
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    report=json.JSONDecoder().raw_decode(data.split("'2026-12-15': ",1)[1])[0]
    expected=json.loads('{"symbols": ["600021", "002173", "600703", "301511", "002185", "SI=F", "01378"], "counts": {"confirmed": 0, "reclaimed": 5, "mixed": 0, "watch": 2}, "events": 10, "names": ["上海电力", "创新医疗", "三安光电", "德福科技", "华天科技", "白银现货", "中国宏桥"], "statuses": {"600021": "reclaimed", "002173": "reclaimed", "600703": "reclaimed", "301511": "reclaimed", "002185": "reclaimed", "SI=F": "watch", "01378": "watch"}, "prices": {"600021": [10.78], "002173": [14.62], "600703": [7.91], "301511": [52.21], "002185": [13.6], "SI=F": [42.0757, 41.9564], "01378": [23.48]}}')
    assert report['tradeDate']=='2026-12-15' and report['title']=='12月15日滚动信号收盘复盘'
    assert {s['symbol'] for s in report['signals']}==set(expected['symbols'])
    assert {k:sum(s['validation']==k for s in report['signals']) for k in expected['counts']}==expected['counts']
    block=json.dumps(report,ensure_ascii=False)
    assert block.count('event_id=')==expected['events']
    for name in expected['names']:
        assert name in block
    for word in ('sina-m1','RSI6','UNAVAILABLE','INSUFFICIENT','105m','yahoo-1m'):
        assert word in block
    assert {s['direction'] for s in report['signals']}=={'SELL'}
    for sig in report['signals']:
        assert sig['validation']==expected['statuses'][sig['symbol']]
        for price in expected['prices'][sig['symbol']]:
            assert str(price) in sig['signalPrices']

def test_archive_2026_12_14_guards_preserved():
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    cat=re.search(r'rollingDailyArticleCatalog = \[(.+?)\];',data,re.S).group(1)
    assert "tradeDate: '2026-12-14', href: '/rolling/insights/2026-12-14/'" in cat
    archive=ROOT/'src/pages/rolling/insights/2026-12-14.astro'
    assert archive.is_file() and "rollingDailyReports['2026-12-14']" in archive.read_text()
    rows=[l.split() for l in (ROOT/'public/_redirects').read_text().splitlines() if l.startswith('/rolling/insights/')]
    old='/rolling/insights/2026-12-14'
    assert [r for r in rows if r[0] in (old,old+'/')]==[[old,old+'/','301']]

def test_previous_2026_12_14_report_preserved():
    # Restored from parent 6ea76870: the 12-14 latest-report contract becomes a previous-day guard.
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    report=json.JSONDecoder().raw_decode(data.split("'2026-12-14': ",1)[1])[0]
    assert report['tradeDate']=='2026-12-14' and report['title']=='12月14日滚动信号收盘复盘'
    assert {s['symbol'] for s in report['signals']}=={'600021','301511','600637','300077'}
    assert {k:sum(s['validation']==k for s in report['signals']) for k in ('confirmed','reclaimed','mixed','watch')}=={'confirmed':3,'reclaimed':0,'mixed':0,'watch':1}
    block=json.dumps(report,ensure_ascii=False)
    assert block.count('event_id=')==4
    for word in ('上海电力','德福科技','东方明珠','国民技术','sina-m1','RSI6','UNAVAILABLE','INSUFFICIENT','105m'):
        assert word in block
    s={s['symbol']:s for s in report['signals']}
    assert s['600021']['validation']=='watch' and '10.93' in s['600021']['signalPrices']
    assert s['301511']['validation']=='confirmed' and '54.26' in s['301511']['signalPrices']
    assert s['600637']['validation']=='confirmed' and '8.01' in s['600637']['signalPrices']
    assert s['300077']['validation']=='confirmed' and '19.41' in s['300077']['signalPrices']
    assert s['600021']['direction']=='BUY' and '观察' in s['600021']['nodes']
    assert {s['direction'] for s in report['signals']}=={'BUY','SELL'}


def test_archive_2026_12_10_guards_preserved():
    # Restored from HEAD: 2026-12-10 archive still exists, so its catalog row, page and single 301 stay guarded.
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    cat=re.search(r'rollingDailyArticleCatalog = \[(.+?)\];',data,re.S).group(1)
    assert "tradeDate: '2026-12-10', href: '/rolling/insights/2026-12-10/'" in cat
    archive=ROOT/'src/pages/rolling/insights/2026-12-10.astro'
    assert archive.is_file() and "rollingDailyReports['2026-12-10']" in archive.read_text()
    rows=[l.split() for l in (ROOT/'public/_redirects').read_text().splitlines() if l.startswith('/rolling/insights/')]
    old='/rolling/insights/2026-12-10'
    assert [r for r in rows if r[0] in (old,old+'/')]==[[old,old+'/','301']]


def test_no_standalone_stock_title():
    page = (ROOT / "src/pages/rolling/insights.astro").read_text(encoding="utf-8")
    assert "<h1>创新医疗" not in page

def test_insights_2026_09_22_archive():
    import re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    assert "'2026-09-29':" in data, 'latest entry missing'
    assert "'2026-09-22':" in data, 'archive 2026-09-22 entry missing'
    assert "'688041'" in data, '海光信息 symbol missing in archive'
    assert "'002173'" in data, '创新医疗 symbol missing in archive'
    assert "'002185'" in data, '华天科技 symbol missing in archive'
    assert "'01378'" in data, '中国宏桥 symbol missing in archive'
    assert "'SI=F'" in data, 'SI=F missing in archive'
    assert '9月22日滚动信号收盘复盘' in data, 'archive title missing'
    assert data.index("'2026-09-28':") < data.index("'2026-09-24':"), 'today must come before archive'
    assert (ROOT / 'src/pages/rolling/insights/2026-09-22.astro').exists(), 'archive static page missing'
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert '/rolling/insights/2026-09-22 /rolling/insights/2026-09-22/ 301' in redirects


def test_insights_2026_09_23():
    import re
    p = ROOT / 'src/data/rolling-daily-insights.ts'
    data = p.read_text(encoding='utf-8')
    assert "'2026-09-23':" in data, 'today report key missing'
    assert "'002185'" in data, '华天科技 symbol missing'
    assert "'002173'" in data, '创新医疗 symbol missing'
    assert "'600021'" in data, '上海电力 symbol missing'
    assert "'600703'" in data, '三安光电 symbol missing'
    assert "'SI=F'" in data, 'SI=F missing'
    assert '9月28日滚动信号收盘复盘' in data, 'title missing'
    assert data.index("'2026-09-28':") < data.index("'2026-09-24':"), 'today must come before prev'
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    assert "rollingDailyReports['2026-12-31']" in page, 'insights.astro not pointing to latest'
    cat = re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, re.S).group(1)
    assert "tradeDate: '2026-12-31'" in cat and "/rolling/insights/'" in cat.split("tradeDate: '2026-12-31'")[1].split('},')[0], 'catalog latest must be today'
    assert (ROOT / 'src/pages/rolling/insights/2026-09-24.astro').exists(), 'archive static page missing'
    assert (ROOT / 'src/pages/rolling/insights/2026-09-22.astro').exists(), 'prev static page missing'
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert '/rolling/insights/2026-09-23 /rolling/insights/2026-09-23/ 301' in redirects
    assert '/rolling/insights/2026-09-22 /rolling/insights/2026-09-22/ 301' in redirects
    # contract: SI=F BUY 3h + 4 SELLs, 002173 confirmed, 002185/600703 reclaimed, 600021 confirmed
    today_block = data[data.index("'2026-09-28': {"):data.index("'2026-09-24': {")]
    assert today_block.count("validation: 'confirmed'") >= 7
    assert today_block.count("validation: 'mixed'") >= 3
    assert 'SI=F' in today_block and '德福科技' in today_block


def test_insights_2026_09_28():
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    assert "'2026-09-28': {" in data, 'today report key missing'
    for code in ("'301511'", "'301362'", "'600703'", "'000021'", "'688825'", "'300077'", "'002185'", "'688041'", "'002173'", "'600637'", "'06809'", "'SI=F'"):
        assert code in data, f'{code} missing'
    assert '9月28日滚动信号收盘复盘' in data, 'title missing'
    assert data.index("'2026-09-28':") < data.index("'2026-09-24':"), 'today before archive'
    assert (ROOT / 'src/pages/rolling/insights/2026-09-24.astro').exists(), 'archive page missing'
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert '/rolling/insights/2026-09-24 /rolling/insights/2026-09-24/ 301' in redirects
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    assert "rollingDailyReports['2026-12-31']" in page


def test_insights_2026_09_29():
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    assert "'2026-09-29': {" in data, 'today report key missing'
    for code in ("'301362'", "'TSLA'", "'SI=F'"):
        assert code in data, f'{code} missing'
    assert '9月29日滚动信号收盘复盘' in data, 'title missing'
    assert data.index("'2026-09-29':") < data.index("'2026-09-28':"), 'today before archive'
    assert (ROOT / 'src/pages/rolling/insights/2026-09-29.astro').exists(), 'archive page missing'
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert '/rolling/insights/2026-09-29 /rolling/insights/2026-09-29/ 301' in redirects
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    assert "rollingDailyReports['2026-12-31']" in page


def test_insights_2026_09_30():
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    assert "'2026-09-30': {" in data, 'today report key missing'
    for code in ("'600021'", "'002185'", "'688041'", "'301362'", "'06809'", "'SI=F'"):
        assert code in data, f'{code} missing'
    assert '9月30日滚动信号收盘复盘' in data, 'title missing'
    assert data.index("'2026-09-30':") < data.index("'2026-09-29':"), 'today before archive'
    assert (ROOT / 'src/pages/rolling/insights/2026-09-29.astro').exists(), 'archive page missing'
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert '/rolling/insights/2026-09-29 /rolling/insights/2026-09-29/ 301' in redirects
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    assert "rollingDailyReports['2026-12-31']" in page
    import re as _re
    cat = _re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, _re.S).group(1)
    assert "tradeDate: '2026-12-31'" in cat, 'catalog latest must be today'


def test_insights_2026_10_08():
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    assert "'2026-10-08': {" in data, 'today report key missing'
    for code in ("'688825'", "'300077'", "'301511'", "'600637'", "'002185'", "'301362'", "'01378'", "'06809'", "'SI=F'"):
        assert code in data, f'{code} missing'
    assert '10月8日滚动信号收盘复盘' in data, 'title missing'
    assert data.index("'2026-10-08':") < data.index("'2026-09-30':"), 'today before archive'
    assert (ROOT / 'src/pages/rolling/insights/2026-09-30.astro').exists(), 'archive page missing'
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert '/rolling/insights/2026-09-30 /rolling/insights/2026-09-30/ 301' in redirects
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    assert "rollingDailyReports['2026-12-31']" in page

def test_insights_2026_10_14():
    import json, re
    data = (ROOT / "src/data/rolling-daily-insights.ts").read_text(encoding="utf-8")
    page = (ROOT / "src/pages/rolling/insights.astro").read_text(encoding="utf-8")
    redirects = (ROOT / "public/_redirects").read_text(encoding="utf-8")
    assert "rollingDailyReports['2026-12-31']" in page, 'insights.astro latest must be 2026-10-15'
    assert "'2026-10-14':" in data, 'archive 2026-10-14 key missing'
    assert "10月14日滚动信号收盘复盘" in data, 'title missing'
    block = data.split("'2026-10-14': ", 1)[1].split(",\n  '2026-10-13':", 1)[0]
    report = json.loads(block)
    assert {s['symbol'] for s in report['signals']} == {'600703', '002185', '01378'}
    assert {k: sum(s['validation'] == k for s in report['signals']) for k in ('confirmed', 'reclaimed', 'mixed', 'watch')} == {'confirmed': 0, 'reclaimed': 0, 'mixed': 0, 'watch': 3}
    assert block.count('event_id=') == 4
    for name in ('三安光电', '华天科技', '中国宏桥'):
        assert name in block, f'{name} missing'
    assert 'UNAVAILABLE' in block, 'UNAVAILABLE marker missing'
    assert 'INSUFFICIENT' in block, 'INSUFFICIENT marker missing'
    assert data.index("'2026-10-14':") < data.index("'2026-10-13':"), 'today must come before archive'
    assert (ROOT / 'src/pages/rolling/insights/2026-10-13.astro').exists(), 'archive 2026-10-13 page missing'
    assert (ROOT / 'src/pages/rolling/insights/2026-10-12.astro').exists(), 'archive 2026-10-12 page missing'
    cat = re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, re.S).group(1)
    assert "tradeDate: '2026-12-31'" in cat and "/rolling/insights/'" in cat.split("tradeDate: '2026-12-31'")[1].split('},')[0], 'catalog latest must be 2026-10-15'
    assert "tradeDate: '2026-10-13'" in cat and "/rolling/insights/2026-10-13/'" in cat.split("tradeDate: '2026-10-13'")[1].split('},')[0], 'catalog must list 2026-10-13 archive'
    assert '/rolling/insights/2026-10-13 /rolling/insights/2026-10-13/ 301' in redirects, '2026-10-13 redirect missing'
    assert '/rolling/insights/2026-10-13/ /rolling/insights/ 301' not in redirects, 'archive must not redirect to root'
    assert '/rolling/insights/2026-10-14 /rolling/insights/2026-10-14/ 301' in redirects, '2026-10-14 redirect missing'



def test_latest_2026_10_15_report_contract():
    import json, re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    block = data.split("'2026-10-15': ",1)[1].split(",\n  '2026-10-14':",1)[0]
    report = json.loads(block)
    assert report['title'] == '10月15日滚动信号收盘复盘'
    assert len(report['signals']) == 7
    counts = {k:sum(s['validation']==k for s in report['signals']) for k in ('confirmed','reclaimed','mixed','watch')}
    assert counts == {'confirmed':0,'reclaimed':1,'mixed':0,'watch':6}, counts
    names = {s['name'] for s in report['signals']}
    for name in ('创新医疗','国民技术','民爆光电','德福科技','东方明珠','中国宏桥','TSLA'):
        assert name in names, name
    assert 'UNAVAILABLE' in block
    assert 'INSUFFICIENT' in block
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    assert "rollingDailyReports['2026-12-31']" in page
    cat = re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, re.S).group(1)
    assert "tradeDate: '2026-12-31'" in cat and "/rolling/insights/'" in cat.split("tradeDate: '2026-12-31'")[1].split('},')[0]
    assert (ROOT / 'src/pages/rolling/insights/2026-10-14.astro').exists()
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert '/rolling/insights/2026-10-15 /rolling/insights/2026-10-15/ 301' in redirects
    assert '/rolling/insights/2026-10-15/ /rolling/insights/ 301' not in redirects

def test_latest_2026_10_16_report_contract():
    import json, re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert "rollingDailyReports['2026-12-31']" in page, 'insights.astro latest must be 2026-10-16'
    block = data.split("'2026-10-16': ", 1)[1].split(",\n  '2026-10-15':", 1)[0]
    report = json.loads(block)
    assert report['title'] == '10月16日滚动信号收盘复盘'
    assert len(report['signals']) == 1
    counts = {k: sum(s['validation'] == k for s in report['signals']) for k in ('confirmed', 'reclaimed', 'mixed', 'watch')}
    assert counts == {'confirmed': 0, 'reclaimed': 0, 'mixed': 0, 'watch': 1}, counts
    names = {s['name'] for s in report['signals']}
    assert names == {'东方明珠'}, names
    assert '"600637"' in block
    assert block.count('首次入库') == 3
    for nid in ('evt_1792130424099_xlqe50', 'evt_1792131317347_sxccbb', 'evt_1792135020502_vd6j7p'):
        assert nid in block
    assert 'UNAVAILABLE' in block
    assert 'INSUFFICIENT' in block
    assert data.index("'2026-10-16':") < data.index("'2026-10-15':")
    assert (ROOT / 'src/pages/rolling/insights/2026-10-15.astro').exists(), 'archive 2026-10-15 page missing'
    cat = re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, re.S).group(1)
    assert f"tradeDate: '2026-12-31'" in cat and "/rolling/insights/'" in cat.split(f"tradeDate: '2026-12-31'")[1].split('},')[0]
    assert '/rolling/insights/2026-10-16 /rolling/insights/2026-10-16/ 301' in redirects
    assert '/rolling/insights/2026-10-16/ /rolling/insights/ 301' not in redirects


def test_previous_2026_10_15_archive_preserved():
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert "'2026-10-15':" in data
    assert '10月15日滚动信号收盘复盘' in data
    assert (ROOT / 'src/pages/rolling/insights/2026-10-15.astro').exists()
    assert '/rolling/insights/2026-10-15 /rolling/insights/2026-10-15/ 301' in redirects
    assert '/rolling/insights/2026-10-15/ /rolling/insights/ 301' not in redirects


def test_latest_2026_10_19_report_contract():
    import json, re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert "rollingDailyReports['2026-12-31']" in page, 'insights.astro latest must be 2026-10-19'
    block = data.split("'2026-10-19': ", 1)[1].split(",\n  '2026-10-16':", 1)[0]
    report = json.loads(block)
    assert report['title'] == '10月19日滚动信号收盘复盘'
    assert [s['symbol'] for s in report['signals']] == ['688825']
    counts = {k: sum(s['validation'] == k for s in report['signals']) for k in ('confirmed', 'reclaimed', 'mixed', 'watch')}
    assert counts == {'confirmed': 1, 'reclaimed': 0, 'mixed': 0, 'watch': 0}, counts
    assert block.count('首次入库') == 2
    for nid in ('evt_1792374005114_qmf3e9', 'evt_1792374307712_rrbdiw'):
        assert nid in block, nid
    for word in ('UNAVAILABLE', 'INSUFFICIENT'):
        assert word in block, word
    assert data.index("'2026-10-19':") < data.index("'2026-10-16':")
    assert (ROOT / 'src/pages/rolling/insights/2026-10-16.astro').exists(), 'archive 2026-10-16 page missing'
    cat = re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, re.S).group(1)
    assert "tradeDate: '2026-12-31'" in cat and "/rolling/insights/'" in cat.split("tradeDate: '2026-12-31'")[1].split('},')[0]
    assert "tradeDate: '2026-10-16'" in cat and "/rolling/insights/2026-10-16/'" in cat.split("tradeDate: '2026-10-16'")[1].split('},')[0]
    assert '/rolling/insights/2026-10-16 /rolling/insights/2026-10-16/ 301' in redirects
    assert '/rolling/insights/2026-10-16/ /rolling/insights/ 301' not in redirects

def test_insights_2026_10_20():
    import json
    import re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    assert "'2026-10-20': {" in data, 'today report key missing'
    for code in ("'01378'", "'06809'", "'SI=F'"):
        assert code in data, f'{code} missing'
    assert '10月20日滚动信号收盘复盘' in data, 'title missing'
    assert data.index("'2026-10-20':") < data.index("'2026-10-19':"), 'today before archive'
    assert (ROOT / 'src/pages/rolling/insights/2026-10-19.astro').exists(), 'archive page missing'
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert '/rolling/insights/2026-10-19 /rolling/insights/2026-10-19/ 301' in redirects
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    assert "rollingDailyReports['2026-12-31']" in page, 'insights.astro latest must be 2026-10-20'
    cat = re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, re.S).group(1)
    first = cat.strip().splitlines()[0]
    assert "tradeDate: '2026-12-31'" in first and "href: '/rolling/insights/'" in first
    assert "/rolling/insights/2026-10-19/" in cat
    block = data.split("'2026-10-20': ", 1)[1].split("\n  '2026-10-19':", 1)[0]
    report = json.loads(block[:block.rstrip().rfind('}') + 1].rstrip().rstrip(','))
    assert [s['symbol'] for s in report['signals']] == ['01378', '06809', 'SI=F']
    assert report['signals'][0]['market'] == '港股'
    assert report['signals'][2]['validation'] == 'reclaimed'

def test_insights_2026_10_21():
    import json
    import re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert "'2026-10-21': {" in data, 'today report key missing'
    assert '10月21日滚动信号收盘复盘' in data, 'title missing'
    assert data.index("'2026-10-21':") < data.index("'2026-10-20':"), 'today before archive'
    block = data.split("'2026-10-21': ", 1)[1].split("\n  '2026-10-20':", 1)[0]
    report = json.loads(block[:block.rstrip().rfind('}') + 1].rstrip().rstrip(','))
    assert report['title'] == '10月21日滚动信号收盘复盘'
    assert [s['symbol'] for s in report['signals']] == ['SI=F', '06809', '01378']
    counts = {k: sum(s['validation'] == k for s in report['signals']) for k in ('confirmed', 'reclaimed', 'mixed', 'watch')}
    assert counts == {'confirmed': 1, 'reclaimed': 2, 'mixed': 0, 'watch': 0}, counts
    for nid in ('evt_1792552202943_juea0s', 'evt_1792564206381_i3hwqk'):
        assert nid in block, nid
    for word in ('UNAVAILABLE', 'INSUFFICIENT'):
        assert word in block, word
    assert "rollingDailyReports['2026-12-31']" in page, 'insights.astro latest must be 2026-10-21'
    assert (ROOT / 'src/pages/rolling/insights/2026-10-20.astro').exists(), 'archive 2026-10-20 page missing'
    assert '/rolling/insights/2026-10-20 /rolling/insights/2026-10-20/ 301' in redirects
    assert '/rolling/insights/2026-10-20/ /rolling/insights/ 301' not in redirects
    cat = re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, re.S).group(1)
    first = cat.strip().splitlines()[0]
    assert "tradeDate: '2026-12-31'" in first and "href: '/rolling/insights/'" in first
    assert "/rolling/insights/2026-10-20/" in cat


def test_latest_report_2026_10_22_contract():
    import json
    data = (ROOT / "src/data/rolling-daily-insights.ts").read_text(encoding="utf-8")
    block = data.split("'2026-10-22': ", 1)[1].split(",\n  '2026-10-21':", 1)[0]
    report = json.loads(block)
    assert report["tradeDate"] == "2026-10-22"
    assert report["title"] == "10月22日滚动信号收盘复盘"
    assert len(report["signals"]) == 12
    counts = {k: sum(s["validation"] == k for s in report["signals"]) for k in ("confirmed", "reclaimed", "mixed", "watch")}
    assert counts["confirmed"] == 8 and counts["reclaimed"] == 0 and counts["mixed"] == 2 and counts["watch"] == 2, counts
    for name in ("长鑫科技", "民爆光电", "东方明珠", "德福科技", "国民技术", "三安光电", "创新医疗", "华天科技", "澜起科技", "中国宏桥", "白银SI=F", "特斯拉"):
        assert name in block, name
    assert block.count("首次入库") >= 12
    assert "UNAVAILABLE" in block and "INSUFFICIENT" in block
    assert (ROOT / "src/pages/rolling/insights/2026-10-21.astro").exists()
    redirects = (ROOT / "public/_redirects").read_text(encoding="utf-8")
    assert "/rolling/insights/2026-10-21 /rolling/insights/2026-10-21/ 301" in redirects
    assert "/rolling/insights/2026-10-21/ /rolling/insights/ 301" not in redirects


def test_latest_report_2026_10_26_contract():
    import json
    import re
    data = (ROOT / "src/data/rolling-daily-insights.ts").read_text(encoding="utf-8")
    page = (ROOT / "src/pages/rolling/insights.astro").read_text(encoding="utf-8")
    redirects = (ROOT / "public/_redirects").read_text(encoding="utf-8")
    assert "rollingDailyReports['2026-12-31']" in page, 'insights.astro latest must be 2026-10-26'
    block = data.split("'2026-10-26': ", 1)[1].split(",\n  '2026-10-23':", 1)[0]
    report = json.loads(block)
    assert report["tradeDate"] == "2026-10-26"
    assert report["title"] == "10月26日滚动信号收盘复盘"
    assert [s["symbol"] for s in report["signals"]] == ["002185", "301511", "06809", "TIPS"]
    counts = {k: sum(s["validation"] == k for s in report["signals"]) for k in ("confirmed", "reclaimed", "mixed", "watch")}
    assert counts == {"confirmed": 2, "reclaimed": 0, "mixed": 0, "watch": 2}, counts
    for name in ("华天科技", "德福科技", "澜起科技"):
        assert name in block, name
    assert '"symbol": "TIPS"' in block
    assert block.count("首次入库") >= 4
    assert "UNAVAILABLE" in block and "INSUFFICIENT" in block
    assert data.index("'2026-10-26':") < data.index("'2026-10-23':")
    assert (ROOT / "src/pages/rolling/insights/2026-10-23.astro").exists(), 'archive 2026-10-23 page missing'
    assert "/rolling/insights/2026-10-23 /rolling/insights/2026-10-23/ 301" in redirects
    assert "/rolling/insights/2026-10-23/ /rolling/insights/ 301" not in redirects
    cat = re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, re.S).group(1)
    first = cat.strip().splitlines()[0]
    assert "tradeDate: '2026-12-31'" in first and "href: '/rolling/insights/'" in first
    assert "/rolling/insights/2026-10-23/" in cat

def test_insights_2026_10_28():
    import re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert "'2026-10-28': {" in data, 'today report key missing'
    assert data.index("'2026-10-28':") < data.index("'2026-10-27':"), 'today before archive'
    block = data[data.index("'2026-10-28': {"):data.index("'2026-10-27': {")]
    assert block.count('"validation":') == 2, 'expect 2 board signal rows'
    assert '华天科技' in block and '"002185"' in block, 'key symbol missing'
    assert 'SI=F' in block, 'key symbol missing'
    assert '多方贴价确认' in block and '空方确认' in block
    assert '10月28日滚动信号收盘复盘' in data, 'title missing'
    assert "rollingDailyReports['2026-12-31']" in page, 'insights.astro latest must be today'
    assert (ROOT / 'src/pages/rolling/insights/2026-10-27.astro').exists(), 'archive static page missing'
    assert '/rolling/insights/2026-10-27 /rolling/insights/2026-10-27/ 301' in redirects
    assert '/rolling/insights/2026-10-27/ /rolling/insights/ 301' not in redirects
    cat = re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, re.S).group(1)
    first = cat.strip().splitlines()[0]
    assert "tradeDate: '2026-12-31'" in first and "href: '/rolling/insights/'" in first
    assert "/rolling/insights/2026-10-27/" in cat


def test_previous_2026_10_27_report_preserved():
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    assert "'2026-10-27': {" in data, 'archive report key missing'
    assert '10月27日滚动信号收盘复盘' in data, 'archive title missing'
    assert '三安光电' in data and '06809' in data, 'archive signal evidence missing'


def test_insights_2026_10_29():
    import json as _json
    import re as _re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert "'2026-10-29': {" in data, 'today report key missing'
    assert data.index("'2026-10-29':") < data.index("'2026-10-28':"), 'today must come before archive'
    start = data.index("'2026-10-29': {") + len("'2026-10-29': ")
    end = data.index("'2026-10-28': {")
    seg = data[start:end].rstrip()
    if seg.endswith(','):
        seg = seg[:-1]
    report = _json.loads(seg)
    assert report['tradeDate'] == '2026-10-29'
    assert report['title'] == '10月29日滚动信号收盘复盘'
    assert [s['symbol'] for s in report['signals']] == ['000021', '002185', '301511', '301362', '300077', '600637', '06809', 'SI=F']
    counts = {k: sum(s['validation'] == k for s in report['signals']) for k in ('confirmed', 'reclaimed', 'mixed', 'watch')}
    assert counts == {'confirmed': 7, 'reclaimed': 1, 'mixed': 0, 'watch': 0}, counts
    for name in ('深科技', '华天科技', '德福科技', '民爆光电', '国民技术', '东方明珠', '澜起科技', '白银SI=F'):
        assert name in seg, name
    assert '空方贴价确认' in seg and '空方收复' in seg
    for word in ('UNAVAILABLE', 'INSUFFICIENT'):
        assert word in seg, word
    assert "rollingDailyReports['2026-12-31']" in page, 'insights.astro latest must be today'
    assert (ROOT / 'src/pages/rolling/insights/2026-10-28.astro').exists(), 'archive 2026-10-28 page missing'
    assert '/rolling/insights/2026-10-28 /rolling/insights/2026-10-28/ 301' in redirects
    assert '/rolling/insights/2026-10-28/ /rolling/insights/ 301' not in redirects
    cat = _re.search(r"rollingDailyArticleCatalog = \[(.+?)\];", data, _re.S).group(1)
    first = cat.strip().splitlines()[0]
    assert "tradeDate: '2026-12-31'" in first and "href: '/rolling/insights/'" in first
    assert "/rolling/insights/2026-10-28/" in cat


def test_insights_2026_10_30_inventory_and_price_honesty():
    import json, re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    block = data.split("'2026-10-30': ", 1)[1].split(",\n  '2026-10-29':", 1)[0]
    report = json.loads(block)
    assert report['title'] == '10月30日滚动信号收盘复盘'
    assert [s['symbol'] for s in report['signals']] == ['688825','300077','002173','01378','600021','AG2701','PS2611','PS2612','XAG-USDT-SWAP']
    assert {k:sum(s['validation']==k for s in report['signals']) for k in ('confirmed','reclaimed','mixed','watch')} == {'confirmed':1,'reclaimed':0,'mixed':0,'watch':8}
    assert block.count('event_id=') == 29
    for name in ('长鑫科技','国民技术','创新医疗','中国宏桥','上海电力'):
        assert name in block
    hk = next(s for s in report['signals'] if s['symbol']=='01378')
    assert hk['validation'] == 'watch' and 'UNAVAILABLE' in hk['signalPrices']
    assert '20m未接入' in block and '1h未接入' in block
    assert 'UNAVAILABLE' in block and 'INSUFFICIENT' in block
    assert 'TSLA' in report['discipline'] and 'SI=F' in report['discipline']
    assert (ROOT / 'src/pages/rolling/insights/2026-10-29.astro').exists()
    redirects = (ROOT / 'public/_redirects').read_text()
    assert '/rolling/insights/2026-10-29 /rolling/insights/2026-10-29/ 301' in redirects
    assert '/rolling/insights/2026-10-29/ /rolling/insights/ 301' not in redirects
    catalog = re.search(r'rollingDailyArticleCatalog = \[(.+?)\];',data,re.S).group(1)
    assert "tradeDate: '2026-12-31'" in catalog.strip().splitlines()[0]


def test_insights_2026_11_02():
    import json
    import re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert "'2026-11-02': {" in data, 'today report key missing'
    assert data.index("'2026-11-02':") < data.index("'2026-10-30':"), 'today must come before archive'
    block = data.split("'2026-11-02': ", 1)[1].split(",\n  '2026-10-30':", 1)[0]
    report = json.loads(block)
    assert report['tradeDate'] == '2026-11-02'
    assert report['title'] == '11月2日滚动信号收盘复盘'
    assert [s['symbol'] for s in report['signals']] == ['600703', '002173', '688825', '01378', 'XAG-USDT-SWAP']
    counts = {k: sum(s['validation'] == k for s in report['signals']) for k in ('confirmed', 'reclaimed', 'mixed', 'watch')}
    assert counts == {'confirmed': 0, 'reclaimed': 2, 'mixed': 1, 'watch': 2}, counts
    assert block.count('event_id=') == 8, block.count('event_id=')
    for name in ('三安光电', '创新医疗', '长鑫科技', '中国宏桥'):
        assert name in block, name
    assert '空方收复' in block and '空方贴价未确认' in block and '空方缺价观察' in block
    for word in ('UNAVAILABLE', 'INSUFFICIENT'):
        assert word in block, word
    assert 'SI=F' in report['discipline']
    assert "rollingDailyReports['2026-12-31']" in page, 'insights.astro latest must be 2026-11-02'
    assert '11月2日滚动信号收盘复盘' in page or report['title'] in data
    assert (ROOT / 'src/pages/rolling/insights/2026-10-30.astro').exists(), 'archive 2026-10-30 page missing'
    assert '/rolling/insights/2026-10-30 /rolling/insights/2026-10-30/ 301' in redirects
    assert '/rolling/insights/2026-10-30/ /rolling/insights/ 301' not in redirects
    cat = re.search(r'rollingDailyArticleCatalog = \[(.+?)\];', data, re.S).group(1)
    first = cat.strip().splitlines()[0]
    assert "tradeDate: '2026-12-31'" in first and "href: '/rolling/insights/'" in first
    assert "tradeDate: '2026-10-30'" in cat and '/rolling/insights/2026-10-30/' in cat


def test_insights_2026_11_27():
    import json, re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    page = (ROOT / 'src/pages/rolling/insights.astro').read_text(encoding='utf-8')
    redirects = (ROOT / 'public/_redirects').read_text(encoding='utf-8')
    assert "'2026-11-27': {" in data, 'today report key missing'
    assert data.index("'2026-11-27':") < data.index("'2026-11-26':"), 'today before archive'
    block = data.split("'2026-11-27': ", 1)[1].split(",\n\n  '2026-11-26':", 1)[0]
    report = json.loads(block)
    assert report['tradeDate'] == '2026-11-27'
    assert report['title'] == '11月27日滚动信号收盘复盘'
    assert [s['symbol'] for s in report['signals']] == ['002173', '301511', '688041', '300077', 'SI=F']
    counts = {k: sum(s['validation'] == k for s in report['signals']) for k in ('confirmed', 'reclaimed', 'mixed', 'watch')}
    assert counts == {'confirmed': 4, 'reclaimed': 0, 'mixed': 0, 'watch': 1}, counts
    for name in ('创新医疗', '德福科技', '海光信息', '国民技术', '白银SI=F'):
        assert name in block, name
    assert block.count('event_id=') >= 5
    assert 'UNAVAILABLE' in block and 'INSUFFICIENT' in block
    assert "rollingDailyReports['2026-12-31']" in page
    assert (ROOT / 'src/pages/rolling/insights/2026-11-26.astro').is_file()
    assert '/rolling/insights/2026-11-26 /rolling/insights/2026-11-26/ 301' in redirects
    assert '/rolling/insights/2026-11-26/ /rolling/insights/ 301' not in redirects
    cat = re.search(r'rollingDailyArticleCatalog = \[(.+?)\];', data, re.S).group(1)
    first = cat.strip().splitlines()[0]
    assert "tradeDate: '2026-12-31'" in first and "href: '/rolling/insights/'" in first
    assert "/rolling/insights/2026-11-26/" in cat


def test_backfilled_2026_12_07_and_12_08_reports():
    import json
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    expected = {
        '2026-12-08': ('12月8日滚动信号收盘复盘', {'002173', '600637', '300077', 'TSLA', 'SI=F'},
                       {'confirmed': 0, 'reclaimed': 3, 'mixed': 1, 'watch': 1}),
        '2026-12-07': ('12月7日滚动信号收盘复盘', {'600021', '600703', '000021', '301511', '688041', '688825', 'SI=F'},
                       {'confirmed': 5, 'reclaimed': 1, 'mixed': 0, 'watch': 1}),
    }
    redirect_rows = [line.split() for line in (ROOT / 'public/_redirects').read_text().splitlines()
                     if line.startswith('/rolling/insights/')]
    catalog = data.split('rollingDailyArticleCatalog = [', 1)[1]
    for date, (title, symbols, counts) in expected.items():
        report = json.JSONDecoder().raw_decode(data.split(f"'{date}': ", 1)[1])[0]
        assert report['title'] == title
        assert report['tradeDate'] == date
        assert {s['symbol'] for s in report['signals']} == symbols
        assert {k: sum(s['validation'] == k for s in report['signals']) for k in counts} == counts
        assert f"tradeDate: '{date}', href: '/rolling/insights/{date}/'" in catalog
        assert (ROOT / f'src/pages/rolling/insights/{date}.astro').is_file()
        page = (ROOT / f'src/pages/rolling/insights/{date}.astro').read_text(encoding='utf-8')
        assert f"rollingDailyReports['{date}']" in page
        alias = f'/rolling/insights/{date}'
        assert [row for row in redirect_rows if row[0] in (alias, alias + '/')] == [[alias, alias + '/', '301']]


def test_every_report_is_reachable_from_the_catalog():
    import re
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    reports = set(re.findall(r"\n\s*'(20\d\d-\d\d-\d\d)':\s*\{", data))
    catalog = re.findall(r"tradeDate: '(20\d\d-\d\d-\d\d)', href: '([^']+)'",
                         data.split('rollingDailyArticleCatalog = [', 1)[1])
    dates = [date for date, _ in catalog]
    assert len(dates) == len(set(dates)), [d for d in dates if dates.count(d) > 1]
    assert reports - set(dates) == set(), sorted(reports - set(dates))
    for date, href in catalog:
        if href == '/rolling/insights/':
            continue
        assert href == f'/rolling/insights/{date}/', (date, href)
        assert (ROOT / f'src/pages/rolling/insights/{date}.astro').is_file(), date


def test_insights_redirects_have_no_duplicate_or_shadowed_archive_rules():
    import re
    rows = [line.split() for line in (ROOT / 'public/_redirects').read_text().splitlines()
            if line.startswith('/rolling/insights/')]
    sources = [row[0] for row in rows]
    assert len(sources) == len(set(sources)), [s for s in sources if sources.count(s) > 1]
    archive_pages = {p.stem for p in (ROOT / 'src/pages/rolling/insights').glob('*.astro')
                     if re.fullmatch(r'20\d\d-\d\d-\d\d', p.stem)}
    for date in sorted(archive_pages):
        rule = [row for row in rows if row[0] == f'/rolling/insights/{date}']
        assert rule == [[f'/rolling/insights/{date}', f'/rolling/insights/{date}/', '301']], (date, rule)
    for source, target, code in rows:
        date = source.strip('/').rsplit('/', 1)[-1]
        if not re.fullmatch(r'20\d\d-\d\d-\d\d', date):
            continue
        page = ROOT / f'src/pages/rolling/insights/{date}.astro'
        if not page.is_file():
            continue
        assert target != '/rolling/insights/', (source, target)
        assert target == f'/rolling/insights/{date}/', (source, target)
        assert source == f'/rolling/insights/{date}', (source, target)


def test_daily_report_component_owns_its_stylesheet():
    # Daily publishing rewrites the page shells and dropped the page-level css import (2026-08-27),
    # leaving /rolling/insights/ and dated archives unstyled. The component must import the sheet itself.
    component = (ROOT / "src/components/RollingDailyInsightReport.astro").read_text(encoding="utf-8")
    assert "import '../styles/rolling-insights.css';" in component.split("---", 2)[1]
    assert (ROOT / "src/styles/rolling-insights.css").is_file()


def test_restored_component_markers_and_plan_range_format_from_previous_contract():
    # Restored from the 2026-12-10 contract: the refresh had dropped these checks.
    component = (ROOT / 'src/components/RollingDailyInsightReport.astro').read_text(encoding='utf-8')
    for marker in ('今日操作结论', '什么时候买', '什么时候卖', '今日信号表', '逐标的计划', '执行纪律'):
        assert marker in component
    data = (ROOT / 'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    report = json.JSONDecoder().raw_decode(data.split("'2026-12-24': ", 1)[1])[0]
    for sig in report['signals']:
        for field in ('buyPlan', 'sellPlan'):
            assert not re.search(r'(?<![\d.])(\d+(?:\.\d+)?)–\1(?![\d.])', sig[field]), (sig['symbol'], field)


def test_previous_2026_12_16_report_preserved():
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    report=json.JSONDecoder().raw_decode(data.split("'2026-12-16': ",1)[1])[0]
    expected=json.loads('{"symbols": ["600021", "600637", "01378", "SI=F"], "counts": {"confirmed": 0, "reclaimed": 2, "mixed": 0, "watch": 2}, "events": 7, "names": ["上海电力", "东方明珠", "中国宏桥", "白银现货"], "statuses": {"600021": "reclaimed", "600637": "reclaimed", "01378": "watch", "SI=F": "watch"}, "prices": {"600021": [10.63, 10.57], "600637": [7.88], "01378": [], "SI=F": [42.6205, 42.3684, 41.827]}}')
    assert report['tradeDate']=='2026-12-16' and report['title']=='12月16日滚动信号收盘复盘'
    assert {s['symbol'] for s in report['signals']}==set(expected['symbols'])
    assert {k:sum(s['validation']==k for s in report['signals']) for k in expected['counts']}==expected['counts']
    block=json.dumps(report,ensure_ascii=False)
    assert block.count('event_id=')==expected['events']
    for name in expected['names']:
        assert name in block
    for word in ('sina-m1','RSI6','UNAVAILABLE','INSUFFICIENT','105m','yahoo-1m'):
        assert word in block
    assert {s['direction'] for s in report['signals']}=={'SELL'}
    for sig in report['signals']:
        assert sig['validation']==expected['statuses'][sig['symbol']]
        for price in expected['prices'][sig['symbol']]:
            assert str(price) in sig['signalPrices']


def test_previous_2026_12_24_report_preserved():
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    report=json.JSONDecoder().raw_decode(data.split("'2026-12-24': ",1)[1])[0]
    expected=json.loads('{"symbols": ["688825", "01378", "06809"], "counts": {"confirmed": 0, "reclaimed": 0, "mixed": 0, "watch": 3}, "events": 4, "names": ["长鑫科技", "中国宏桥", "澜起科技"], "statuses": {"688825": "watch", "01378": "watch", "06809": "watch"}, "prices": {"688825": [37.17], "01378": [23.48, 23.1], "06809": [261.2]}}')
    assert report['tradeDate']=='2026-12-24' and report['title']=='12月24日滚动信号收盘复盘'
    assert {s['symbol'] for s in report['signals']}==set(expected['symbols'])
    assert {k:sum(s['validation']==k for s in report['signals']) for k in expected['counts']}==expected['counts']
    block=json.dumps(report,ensure_ascii=False)
    assert block.count('event_id=')==expected['events']
    for name in expected['names']:
        assert name in block
    for word in ('sina-m1','RSI6','UNAVAILABLE','INSUFFICIENT','105m','webhook'):
        assert word in block
    assert {s['direction'] for s in report['signals']}=={'SELL','BUY'}
    for sig in report['signals']:
        assert sig['validation']==expected['statuses'][sig['symbol']]
        for price in expected['prices'][sig['symbol']]:
            assert str(price) in sig['signalPrices']
    assert "rollingDailyReports['2026-12-24']" in (ROOT/'src/pages/rolling/insights/2026-12-24.astro').read_text()
    cat=re.search(r'rollingDailyArticleCatalog = \[(.+?)\];',data,re.S).group(1)
    dates=re.findall(r"tradeDate: '([0-9-]+)'",cat)
    assert dates==sorted(set(dates),reverse=True)
    assert "tradeDate: '2026-12-24', href: '/rolling/insights/2026-12-24/'" in cat
    assert "tradeDate: '2026-12-23', href: '/rolling/insights/2026-12-23/'" in cat
    archive=ROOT/'src/pages/rolling/insights/2026-12-24.astro'
    assert archive.is_file() and "rollingDailyReports['2026-12-24']" in archive.read_text()
    rows=[l.split() for l in (ROOT/'public/_redirects').read_text().splitlines() if l.startswith('/rolling/insights/')]
    old='/rolling/insights/2026-12-24'
    assert [r for r in rows if r[0] in (old,old+'/')]==[[old,old+'/','301']]
    for alias in ('/rolling/insights/2026-12-31','/rolling/insights/2026-12-31/'):
        assert [r for r in rows if r[0]==alias]==[[alias,'/rolling/insights/','302']]



def test_previous_2026_12_25_report_preserved():
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    report=json.JSONDecoder().raw_decode(data.split("'2026-12-25': ",1)[1])[0]
    expected={"symbols": ["002173", "600703", "301511", "688825", "002185"], "counts": {"confirmed": 4, "reclaimed": 1, "mixed": 0, "watch": 0}, "events": 9, "names": ["创新医疗", "三安光电", "德福科技", "长鑫科技", "华天科技"]}
    assert report['tradeDate']=='2026-12-25' and report['title']=='12月25日滚动信号收盘复盘'
    assert {s['symbol'] for s in report['signals']}==set(expected['symbols'])
    assert {k:sum(s['validation']==k for s in report['signals']) for k in expected['counts']}==expected['counts']
    block=json.dumps(report,ensure_ascii=False)
    assert block.count('event_id=')==expected['events']
    for name in expected['names']: assert name in block
    assert '其余启用标的今日 D1 无新增，不把历史冒充今日' in report['summary']
    for word in ('sina-m1','RSI6','UNAVAILABLE','iWenCai','收盘侧'): assert word in block
    assert "rollingDailyReports['2026-12-25']" in (ROOT/'src/pages/rolling/insights/2026-12-25.astro').read_text()
    cat=re.search(r'rollingDailyArticleCatalog = \[(.+?)\];',data,re.S).group(1)
    dates=re.findall(r"tradeDate: '([0-9-]+)'",cat)
    assert dates==sorted(set(dates),reverse=True)
    assert "tradeDate: '2026-12-25', href: '/rolling/insights/2026-12-25/'" in cat
    assert "tradeDate: '2026-12-24', href: '/rolling/insights/2026-12-24/'" in cat
    archive=ROOT/'src/pages/rolling/insights/2026-12-24.astro'
    assert archive.is_file() and "rollingDailyReports['2026-12-24']" in archive.read_text()
    rows=[l.split() for l in (ROOT/'public/_redirects').read_text().splitlines() if l.startswith('/rolling/insights/')]
    assert [r for r in rows if r[0] in ('/rolling/insights/2026-12-24','/rolling/insights/2026-12-24/')]==[['/rolling/insights/2026-12-24','/rolling/insights/2026-12-24/','301']]
    for alias in ('/rolling/insights/2026-12-31','/rolling/insights/2026-12-31/'):
        assert [r for r in rows if r[0]==alias]==[[alias,'/rolling/insights/','302']]



def test_latest_daily_report_contract_and_archive():
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    report=json.JSONDecoder().raw_decode(data.split("'2026-12-31': ",1)[1])[0]
    expected={'symbols': ['SI=F', '01378'], 'counts': {'confirmed': 0, 'reclaimed': 0, 'mixed': 0, 'watch': 2}, 'events': 4, 'names': ['白银现货', '中国宏桥']}
    assert report['tradeDate']=='2026-12-31' and report['title']=='12月31日滚动信号收盘复盘'
    assert {s['symbol'] for s in report['signals']}==set(expected['symbols'])
    assert {k:sum(s['validation']==k for s in report['signals']) for k in expected['counts']}==expected['counts']
    block=json.dumps(report,ensure_ascii=False)
    assert block.count('event_id=')==expected['events']
    for name in expected['names']: assert name in block
    assert '其余启用标的今日 D1 无新增，不把历史冒充今日' in report['summary']
    for word in ('webhook','RSI6','UNAVAILABLE','iWenCai','收盘侧'): assert word in block
    assert "rollingDailyReports['2026-12-31']" in (ROOT/'src/pages/rolling/insights.astro').read_text()
    cat=re.search(r'rollingDailyArticleCatalog = \[(.+?)\];',data,re.S).group(1)
    dates=re.findall(r"tradeDate: '([0-9-]+)'",cat)
    assert dates==sorted(set(dates),reverse=True)
    assert "tradeDate: '2026-12-31', href: '/rolling/insights/'" in cat
    assert "tradeDate: '2026-12-30', href: '/rolling/insights/2026-12-30/'" in cat
    archive=ROOT/'src/pages/rolling/insights/2026-12-30.astro'
    assert archive.is_file() and "rollingDailyReports['2026-12-30']" in archive.read_text()
    rows=[l.split() for l in (ROOT/'public/_redirects').read_text().splitlines() if l.startswith('/rolling/insights/')]
    assert [r for r in rows if r[0] in ('/rolling/insights/2026-12-30','/rolling/insights/2026-12-30/')]==[['/rolling/insights/2026-12-30','/rolling/insights/2026-12-30/','301']]
    for alias in ('/rolling/insights/2026-12-31','/rolling/insights/2026-12-31/'):
        assert [r for r in rows if r[0]==alias]==[[alias,'/rolling/insights/','302']]



def test_previous_2026_12_30_report_preserved():
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    report=json.JSONDecoder().raw_decode(data.split("'2026-12-30': ",1)[1])[0]
    expected={'symbols': ['002173', '301511', '301362', '002185', 'SI=F'], 'counts': {'confirmed': 0, 'reclaimed': 3, 'mixed': 1, 'watch': 1}, 'events': 9, 'names': ['创新医疗', '德福科技', '民爆光电', '华天科技', '白银现货']}
    assert report['tradeDate']=='2026-12-30' and report['title']=='12月30日滚动信号收盘复盘'
    assert {s['symbol'] for s in report['signals']}==set(expected['symbols'])
    assert {k:sum(s['validation']==k for s in report['signals']) for k in expected['counts']}==expected['counts']
    block=json.dumps(report,ensure_ascii=False)
    assert block.count('event_id=')==expected['events']
    for name in expected['names']: assert name in block
    assert '其余启用标的今日 D1 无新增，不把历史冒充今日' in report['summary']
    for word in ('sina-m1','RSI6','UNAVAILABLE','iWenCai','收盘侧'): assert word in block
    assert "rollingDailyReports['2026-12-30']" in (ROOT/'src/pages/rolling/insights/2026-12-30.astro').read_text()
    cat=re.search(r'rollingDailyArticleCatalog = \[(.+?)\];',data,re.S).group(1)
    dates=re.findall(r"tradeDate: '([0-9-]+)'",cat)
    assert dates==sorted(set(dates),reverse=True)
    assert "tradeDate: '2026-12-30', href: '/rolling/insights/2026-12-30/'" in cat
    assert "tradeDate: '2026-12-28', href: '/rolling/insights/2026-12-28/'" in cat
    archive=ROOT/'src/pages/rolling/insights/2026-12-28.astro'
    assert archive.is_file() and "rollingDailyReports['2026-12-28']" in archive.read_text()
    rows=[l.split() for l in (ROOT/'public/_redirects').read_text().splitlines() if l.startswith('/rolling/insights/')]
    assert [r for r in rows if r[0] in ('/rolling/insights/2026-12-28','/rolling/insights/2026-12-28/')]==[['/rolling/insights/2026-12-28','/rolling/insights/2026-12-28/','301']]
    for alias in ('/rolling/insights/2026-12-31','/rolling/insights/2026-12-31/'):
        assert [r for r in rows if r[0]==alias]==[[alias,'/rolling/insights/','302']]


def test_previous_2026_12_28_report_preserved():
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    report=json.JSONDecoder().raw_decode(data.split("'2026-12-28': ",1)[1])[0]
    expected={'symbols': ['002173', '300077', '002185', 'SI=F', '01378', '06809'], 'counts': {'confirmed': 2, 'reclaimed': 0, 'mixed': 0, 'watch': 4}, 'events': 14, 'names': ['创新医疗', '国民技术', '华天科技', '白银现货', '中国宏桥', '澜起科技']}
    assert report['tradeDate']=='2026-12-28' and report['title']=='12月28日滚动信号收盘复盘'
    assert {s['symbol'] for s in report['signals']}==set(expected['symbols'])
    assert {k:sum(s['validation']==k for s in report['signals']) for k in expected['counts']}==expected['counts']
    block=json.dumps(report,ensure_ascii=False)
    assert block.count('event_id=')==expected['events']
    for name in expected['names']: assert name in block
    assert '其余启用标的今日 D1 无新增，不把历史冒充今日' in report['summary']
    for word in ('sina-m1','RSI6','UNAVAILABLE','iWenCai','收盘侧'): assert word in block
    assert "rollingDailyReports['2026-12-28']" in (ROOT/'src/pages/rolling/insights/2026-12-28.astro').read_text()
    cat=re.search(r'rollingDailyArticleCatalog = \[(.+?)\];',data,re.S).group(1)
    dates=re.findall(r"tradeDate: '([0-9-]+)'",cat)
    assert dates==sorted(set(dates),reverse=True)
    assert "tradeDate: '2026-12-28', href: '/rolling/insights/2026-12-28/'" in cat
    assert "tradeDate: '2026-12-25', href: '/rolling/insights/2026-12-25/'" in cat
    archive=ROOT/'src/pages/rolling/insights/2026-12-25.astro'
    assert archive.is_file() and "rollingDailyReports['2026-12-25']" in archive.read_text()
    rows=[l.split() for l in (ROOT/'public/_redirects').read_text().splitlines() if l.startswith('/rolling/insights/')]
    assert [r for r in rows if r[0] in ('/rolling/insights/2026-12-25','/rolling/insights/2026-12-25/')]==[['/rolling/insights/2026-12-25','/rolling/insights/2026-12-25/','301']]
    for alias in ('/rolling/insights/2026-12-31','/rolling/insights/2026-12-31/'):
        assert [r for r in rows if r[0]==alias]==[[alias,'/rolling/insights/','302']]



def test_previous_2026_12_23_report_preserved():
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    report=json.JSONDecoder().raw_decode(data.split("'2026-12-23': ",1)[1])[0]
    expected=json.loads('{"symbols": ["600021", "000021", "301511", "688825", "300077", "002185", "SI=F", "06809", "TSLA"], "counts": {"confirmed": 0, "reclaimed": 0, "mixed": 0, "watch": 9}, "events": 19, "names": ["上海电力", "深科技", "德福科技", "长鑫科技", "国民技术", "华天科技", "白银现货", "澜起科技", "特斯拉"], "statuses": {"600021": "watch", "000021": "watch", "301511": "watch", "688825": "watch", "300077": "watch", "002185": "watch", "SI=F": "watch", "06809": "watch", "TSLA": "watch"}, "prices": {"600021": [10.5, 10.53, 10.49, 10.41], "000021": [23.81], "301511": [48.1, 48.09], "688825": [37.17, 37.04], "300077": [17.5], "002185": [13, 12.95], "SI=F": [41.1775, 41.0762], "06809": [], "TSLA": [386.38]}}')
    assert report['tradeDate']=='2026-12-23' and report['title']=='12月23日滚动信号收盘复盘'
    assert {s['symbol'] for s in report['signals']}==set(expected['symbols'])
    assert {k:sum(s['validation']==k for s in report['signals']) for k in expected['counts']}==expected['counts']
    block=json.dumps(report,ensure_ascii=False)
    assert block.count('event_id=')==expected['events']
    for name in expected['names']:
        assert name in block
    for word in ('sina-m1','RSI6','UNAVAILABLE','INSUFFICIENT','105m','webhook'):
        assert word in block
    assert {s['direction'] for s in report['signals']}=={'SELL','MIXED'}
    for sig in report['signals']:
        assert sig['validation']==expected['statuses'][sig['symbol']]
        for price in expected['prices'][sig['symbol']]:
            assert str(price) in sig['signalPrices']


def test_archive_2026_12_16_guards_preserved():
    data=(ROOT/'src/data/rolling-daily-insights.ts').read_text(encoding='utf-8')
    assert "tradeDate: '2026-12-16', href: '/rolling/insights/2026-12-16/'" in data
    page=ROOT/'src/pages/rolling/insights/2026-12-16.astro'
    assert page.is_file() and "rollingDailyReports['2026-12-16']" in page.read_text()
    rows=[l.split() for l in (ROOT/'public/_redirects').read_text().splitlines() if l.startswith('/rolling/insights/')]
    old='/rolling/insights/2026-12-16'
    assert [r for r in rows if r[0] in (old,old+'/')]==[[old,old+'/','301']]
