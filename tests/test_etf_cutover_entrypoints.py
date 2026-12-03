"""Offline entry-point regressions; data and side-effect boundaries are explicit."""
import json
import sys
from datetime import date, datetime, timedelta

import pytest
from etf_pool_test_policy import etf_pool_rehearsal

from scripts import check_a_share_cron_gate as gate, generate_garden_pool as generator
from scripts import update_a_share_bar_cache as importer
from scripts.etf_bar_cache import connect, upsert_bars
from scripts.formal_etf_pool import ALL_NEW_MEMBERS, LEGACY_MEMBERS, NEW_MEMBERS, rehearsal_new_members as active_new_members, expected_pool_size
from test_formal_etf_pool_cutover import pool_snapshot, OLD, NEW


pytestmark = pytest.mark.usefixtures("etf_pool_rehearsal")

def bars(code, market, end, *, source='tencent-qfqday', count=26):
    day = date.fromisoformat(end)
    sessions = []
    while len(sessions) < count:
        if day.weekday() < 5:
            sessions.append(day.isoformat())
        day -= timedelta(days=1)
    return [dict(symbol=code, market=market, trade_date=d, source=source, adjustment='qfq',
                 open=1.0, close=1.0, low=.99, high=1.01, is_final=True) for d in reversed(sessions)]


@pytest.mark.parametrize('day,stage,cache_day,legacy,missing,calendar,expected', [
    ('2026-12-02', '22:00', OLD, 91, None, True, 'final qfq'),
    ('2026-12-02', '22:00', '2026-12-02', 82, '159949', True, '159949'),
    ('2026-12-02', '22:00', '2026-12-02', 81, None, True, 'coverage'),
    ('2026-12-02', '22:00', '2026-12-02', 82, None, True, None),
    ('2026-12-02', '11:30', OLD, 91, None, True, 'final qfq'),
    ('2026-12-02', '08:30', '2026-12-01', 82, None, None, 'calendar'),
    ('2026-12-02', '11:30', '2026-12-01', 82, None, True, None),
    (OLD, '22:00', '2026-11-26', 91, None, True, 'final qfq'),
])
def test_gate_reads_exact_session_and_member_from_sqlite(day, stage, cache_day, legacy, missing, calendar,
                                                          expected, tmp_path, monkeypatch, capsys):
    required = day if stage == '22:00' else '2026-12-01'
    pool = pool_snapshot(day, expected_pool_size(day))
    pool['latest_trade_date'] = required
    for row in pool['all_rows']:
        row['date'] = required
    p = tmp_path / 'pool.json'
    p.write_text(json.dumps(pool))
    dbpath = tmp_path / 'bars.db'
    with connect(dbpath) as db:
        for code, (market, _) in list(LEGACY_MEMBERS.items())[:legacy]:
            upsert_bars(db, bars(code, market, cache_day, source='tencent', count=1))
        if day != OLD:
            for code, (market, _, _) in active_new_members(day).items():
                upsert_bars(db, bars(code, market, cache_day if code != missing else '2026-12-01'))
    before = p.read_bytes()
    monkeypatch.setattr(gate, 'DB', dbpath)
    monkeypatch.setattr(gate, 'POOL', p)
    monkeypatch.setattr(gate, 'is_trading_day', lambda d: (True if d == day else calendar, 'fixture-calendar'))
    monkeypatch.setattr(gate, 'pending_public_changes', lambda d: False)
    monkeypatch.setattr(gate, 'nightly_precheck_ready', lambda d: True)
    # A completed article cannot launder missing 22:00 cache evidence.
    article = '22:00' if expected == '159949' else ''
    monkeypatch.setattr(sys, 'argv', ['gate', '--stage', stage, '--now', f'{day}T{stage}:00+08:00',
                                    '--quote-timestamp', day.replace('-', '') + '113000', '--article-stage', article])
    assert gate.main() == (2 if expected else 0)
    result = json.loads(capsys.readouterr().out)
    assert (expected in result['reason'] if expected else result['decision'] == 'run'), result
    assert p.read_bytes() == before


@pytest.fixture
def article_gate(tmp_path, monkeypatch, capsys):
    def run(stage, *, day='2026-12-02', previous='2026-12-01', missing_cache=None,
            missing_pool=None, published=True, opened=True, at=None):
        plan = previous if stage == '08:30' else day
        pool = pool_snapshot(plan, expected_pool_size(plan))
        pool.update(latest_trade_date=previous, session_phase='close' if plan == previous else 'intraday')
        for row in pool['all_rows']:
            row['date'] = previous
            if row['code'] == missing_pool:
                row['return_basis'] = 'none'
        pool_file = tmp_path / 'pool.json'
        pool_file.write_text(json.dumps(pool))
        db_file = tmp_path / 'bars.db'
        if opened:
            with connect(db_file) as db:
                for code, (market, _) in LEGACY_MEMBERS.items():
                    upsert_bars(db, bars(code, market, previous, source='tencent', count=1))
                if day >= NEW:
                    for code, (market, _, _) in active_new_members(day).items():
                        # A later bar and a long history cannot fill the missing exact end.
                        rows = bars(code, market, day, count=28) if code == missing_cache else bars(code, market, previous)
                        upsert_bars(db, [r for r in rows if code != missing_cache or r['trade_date'] != previous])
        article = tmp_path / 'src/content/blog' / f'{day}.md'
        article.parent.mkdir(parents=True)
        if published:
            article.write_text(f'---\nstage: "{stage}"\n---\nPublished fixture\n')
        tracked = {p: p.read_bytes() if p.exists() else None for p in (pool_file, db_file, article)}
        monkeypatch.setattr(gate, 'ROOT', tmp_path)
        monkeypatch.setattr(gate, 'POOL', pool_file)
        monkeypatch.setattr(gate, 'DB', db_file)
        monkeypatch.setattr(gate, 'NIGHTLY_STATUS', tmp_path / 'status.json')
        monkeypatch.setattr(gate, 'NIGHTLY_CHAIN_READY', tmp_path / 'chain.json')
        monkeypatch.setattr(gate, 'is_trading_day', lambda d: (opened if d == day else d == previous, 'fixture-calendar'))
        monkeypatch.setattr(gate, 'pending_public_changes', lambda _: False)
        quote_day = previous if published or stage == '08:30' else day
        monkeypatch.setattr(sys, 'argv', ['gate', '--stage', stage, '--now', f'{day}T{at or stage}:00+08:00',
                                        '--quote-timestamp', quote_day.replace('-', '') + '113000'])
        rc = gate.main()
        result = json.loads(capsys.readouterr().out)
        assert result['article_stage'] == (stage if published else None)
        assert {p: p.read_bytes() if p.exists() else None for p in tracked} == tracked
        return rc, result

    return run


@pytest.mark.parametrize('stage', ['08:30', '11:30', '14:30'])
@pytest.mark.parametrize('code', set(ALL_NEW_MEMBERS) - {'159845'})
def test_completed_article_cannot_mask_missing_new_member_cache(article_gate, stage, code):
    rc, result = article_gate(stage, missing_cache=code)
    assert result['qfq_coverage'] == 91
    assert result['required_qfq_date'] == '2026-12-01'
    assert result['new_member_qfq_dates'] == {
        member: None if member == code else '2026-12-01' for member in ALL_NEW_MEMBERS if member != '159845'
    }
    assert (rc, result['decision'], result['reason']) == (
        2, 'blocked', f'new-member qfq 2026-12-01 missing or stale: {code}',
    )


@pytest.mark.parametrize('stage', ['08:30', '11:30', '14:30'])
@pytest.mark.parametrize('code', set(ALL_NEW_MEMBERS) - {'159845'})
def test_completed_article_cannot_mask_missing_new_member_pool_evidence(article_gate, stage, code):
    rc, result = article_gate(stage, missing_pool=code)
    assert (rc, result['decision']) == (2, 'blocked')
    assert f'{code}: verified qfq' in result['reason']


@pytest.mark.parametrize('stage', ['08:30', '11:30', '14:30'])
@pytest.mark.parametrize('state,decision', [('unpublished', 'run'), ('published', 'idempotent'),
                                            ('published-outside-window', 'idempotent'),
                                            ('unpublished-outside-window', 'blocked')])
def test_gate_with_complete_new_member_evidence_respects_publication_and_window(article_gate, stage, state, decision):
    rc, result = article_gate(stage, published=state.startswith('published'),
                              at='16:00' if state.endswith('outside-window') else None)
    assert (rc, result['decision']) == (2 if decision == 'blocked' else 0, decision)
    assert result['new_member_qfq_dates'] == dict.fromkeys(set(ALL_NEW_MEMBERS) - {'159845'}, '2026-12-01')
    if decision == 'idempotent':
        assert result['reason'] == 'article stage already complete'
    elif decision == 'blocked':
        assert result['reason'] == f'outside {stage} execution window'


def test_closed_calendar_keeps_idempotency_without_cache(article_gate):
    rc, result = article_gate('14:30', day='2026-12-05', previous='2026-12-04', opened=False)
    assert (rc, result['decision'], result['reason']) == (0, 'idempotent', 'exchange calendar is closed')
    assert result['required_qfq_date'] is result['new_member_qfq_dates'] is None


@pytest.mark.parametrize('published,decision', [(False, 'run'), (True, 'idempotent')])
def test_first_premarket_accepts_legacy_snapshot_with_new_member_cache(article_gate, published, decision):
    rc, result = article_gate('08:30', day=NEW, previous=OLD, published=published)
    assert (rc, result['decision'], result['pool_count']) == (0, decision, 91)
    assert result['required_qfq_date'] == OLD
    assert result['new_member_qfq_dates'] == dict.fromkeys(NEW_MEMBERS, OLD)


@pytest.mark.parametrize('published,decision', [(False, 'run'), (True, 'idempotent')])
def test_historical_gate_accepts_legacy_91_without_new_members(article_gate, published, decision):
    rc, result = article_gate('11:30', day=OLD, previous='2026-11-26', published=published,
                              at='16:00' if published else None)
    assert (rc, result['decision'], result['pool_count'], result['qfq_coverage']) == (0, decision, 91, 91)
    assert result['new_member_qfq_dates'] is None


def test_importer_rejects_evaluation_override_before_side_effects(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('A_SHARE_EVALUATION_DATE', OLD)
    monkeypatch.setattr(sys, 'argv', ['importer', '--db', str(tmp_path / 'bars.db')])
    monkeypatch.setattr(importer, 'load_cf_credentials', lambda: pytest.fail('credentials read'))
    assert importer.main() == 2
    assert 'A_SHARE_EVALUATION_DATE' in json.loads(capsys.readouterr().out)['errors'][0]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("prewarm,expected", [(False, 0), (True, 0)])
def test_importer_prewarms_complete_next_version(prewarm, expected, tmp_path, monkeypatch, capsys):
    import sqlite3
    day = "2026-12-02"

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(day + "T22:00:00+08:00").astimezone(tz)

    monkeypatch.setattr(importer, "datetime", Clock)
    monkeypatch.setattr(importer, "load_cf_credentials", lambda: False)
    monkeypatch.setattr(gate, "is_trading_day", lambda d: (True, "fixture-calendar"))
    from scripts import formal_etf_pool as formal
    monkeypatch.setattr(formal, "active_new_members", lambda day: {})
    monkeypatch.setattr(importer, "fetch_primary_history", lambda item, count, **kwargs: (
        bars(item["code"], item["market"], day, source="tencent", count=1), "tencent"))
    requested = []

    def provider(item, minimum, *, end, request_count):
        requested.append(item["code"])
        return bars(item["code"], item["market"], end, source="tencent-qfqday", count=96), "tencent-qfqday"

    monkeypatch.setattr(importer, "fetch_verified_history", provider)
    argv = ["import", "--db", str(tmp_path / "etf-compass.db"), "--kronos-window"]
    if prewarm:
        argv.append("--prewarm-next")
    monkeypatch.setattr(sys, "argv", argv)
    assert importer.main() == expected
    receipt = json.loads(capsys.readouterr().out)
    assert set(receipt.get("new_members", {})) == (set(ALL_NEW_MEMBERS) if prewarm else set())
    if prewarm:
        assert set(requested) == set(ALL_NEW_MEMBERS)
        assert all(state["ok"] for state in receipt["new_members"].values())
        with sqlite3.connect(tmp_path / "etf-compass.db") as db:
            stored = {row[0] for row in db.execute(
                "SELECT DISTINCT symbol FROM daily_bars WHERE adjustment='qfq' AND trade_date=? AND is_final=1",
                (day,),
            )}
        assert set(ALL_NEW_MEMBERS) <= stored


@pytest.mark.parametrize("legacy,missing,legacy_day,expected", [
    (81, None, '2026-12-02', 2), (82, None, '2026-12-02', 0),
    (91, '588200', '2026-12-02', 2), (91, '159949', '2026-12-02', 2),
    (91, None, OLD, 2),
])
def test_importer_counts_legacy_and_each_new_member_separately(legacy, missing, legacy_day, expected, tmp_path, monkeypatch, capsys):
    import sqlite3
    day = '2026-12-02'
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(day + 'T22:00:00+08:00').astimezone(tz)
    dbpath = tmp_path / 'bars.db'
    monkeypatch.setattr(importer, 'datetime', Clock)
    monkeypatch.setattr(importer, 'load_cf_credentials', lambda: False)
    monkeypatch.setattr(gate, 'is_trading_day', lambda d: (True, 'fixture-calendar'))
    allowed = set(list(LEGACY_MEMBERS)[:legacy])
    def provider(item, count, **kwargs):
        code, market = item['code'], item['market']
        source = 'tencent-qfqday' if code in ALL_NEW_MEMBERS else 'tencent'
        end = ('2026-12-01' if code == missing else day) if code in ALL_NEW_MEMBERS else legacy_day
        return (bars(code, market, end, source=source)
                if code in allowed or code in ALL_NEW_MEMBERS else []), source
    monkeypatch.setattr(importer, 'fetch_primary_history', provider)
    monkeypatch.setattr(sys, 'argv', ['importer', '--db', str(dbpath)])
    assert importer.main() == expected
    receipt = json.loads(capsys.readouterr().out)
    assert receipt['legacy_succeeded'] == (legacy if legacy_day == day else 0)
    assert {c: s['ok'] for c, s in receipt['new_members'].items()} == {c: c != missing for c in set(ALL_NEW_MEMBERS) - {'159845'}}
    with sqlite3.connect(dbpath) as db:
        status, detail = db.execute("SELECT status,detail FROM source_audit WHERE source='import:tencent'").fetchone()
    assert json.loads(detail) == receipt
    assert status == ('blocked' if expected else 'ok')


def test_replay_without_scratch_is_rejected_before_cache_open(monkeypatch, capsys):
    monkeypatch.setenv('A_SHARE_EVALUATION_DATE', OLD)
    monkeypatch.delenv('A_SHARE_REPLAY_DIR', raising=False)
    monkeypatch.setattr(generator, 'now_cn', lambda: datetime.fromisoformat('2026-12-02T22:00:00+08:00'))
    monkeypatch.setattr(generator, 'cache_connect', lambda *a: pytest.fail('opened rolling SQLite'))
    assert generator.main() == 2
    assert 'A_SHARE_REPLAY_DIR' in capsys.readouterr().err


def test_live_quote_rejects_wrong_exchange_and_stale_source_time(monkeypatch):
    import subprocess
    at = datetime.fromisoformat('2026-12-02T11:30:00+08:00')
    item = {'market': 'XSHE', 'code': '159949'}
    def stock_api(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps([
            {'code': 'SH159949', 'now': 99, 'yesterday': 1, 'low': 1, 'high': 99, 'percent': 98},
        ]))
    monkeypatch.setattr(generator.subprocess, 'run', stock_api)
    monkeypatch.setattr(generator, 'now_cn', lambda: at)
    def offline(*a, **k):
        raise OSError('offline fixture')
    import urllib.request
    monkeypatch.setattr(urllib.request, 'urlopen', offline)
    assert generator.fetch_quotes([item]) == {}


def test_cache_rejects_raw_cross_split_even_under_qfqday_label(tmp_path):
    from scripts.etf_bar_cache import get_bars
    rows = bars('588200', 'XSHG', '2026-07-22', count=3)
    with connect(tmp_path / 'split.db') as db:
        for row, close in zip(rows, (3.539, 1.349, 1.304)):
            row.update(open=close, high=close, low=close, close=close)
        upsert_bars(db, rows)
        with pytest.raises(ValueError, match='588200.*split'):
            get_bars(db, 'XSHG', '588200')
        rows[0].update(open=1.18, high=1.18, low=1.18, close=1.18)
        upsert_bars(db, rows)
        assert len(get_bars(db, 'XSHG', '588200')) == 3


@pytest.mark.parametrize('field,value', [('price', None), ('price', float('inf')),
                                        ('daily_close', True), ('kline_source', 'eastmoney-qfq-cache')])
def test_added_shanghai_member_cannot_claim_invalid_price_or_eastmoney(field, value):
    from scripts.formal_etf_pool import require_price_evidence
    pool = pool_snapshot(NEW, 93)
    next(row for row in pool['all_rows'] if row['code'] == '588200')[field] = value
    with pytest.raises(ValueError, match='588200'):
        require_price_evidence(pool, NEW)


@pytest.mark.parametrize("history,expected", [(26, 2), (95, 2), (96, 0)])
def test_nightly_importer_enforces_kronos_window(tmp_path, monkeypatch, capsys, history, expected):
    day = "2026-12-02"
    from scripts import formal_etf_pool as formal
    monkeypatch.setattr(formal, "PRODUCTION_97_EFFECTIVE_DATE", day)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat(day + "T22:00:00+08:00")
    monkeypatch.setattr(importer, "datetime", Clock)
    monkeypatch.setattr(importer.calendar, "completed_session", lambda *_a, **_k: (day, "test"))
    monkeypatch.setattr(importer, "load_cf_credentials", lambda: False)
    requested = []
    def provider(item, minimum, *, end, request_count):
        requested.append((item["code"], minimum, end, request_count))
        return bars(item["code"], item["market"], end, count=history), "tencent-qfqday"
    monkeypatch.setattr(importer, "fetch_verified_history", provider)
    monkeypatch.setattr(sys, "argv", ["import", "--db", str(tmp_path / "etf-compass.db"),
                                      "--symbols", "159723", "--kronos-window"])
    assert importer.main() == expected
    receipt = json.loads(capsys.readouterr().out)
    assert requested == [("159723", 96, day, 257)]
    assert receipt["new_members"]["159723"]["ok"] is (expected == 0)
