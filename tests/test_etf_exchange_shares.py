"""Offline characterization and storage tests; every HTTP response is injected."""
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from scripts import collect_etf_exchange_shares as c

ROOT = Path(__file__).resolve().parents[1]
CN = ZoneInfo('Asia/Shanghai')
NOW = datetime(2026, 12, 2, 21, 41, tzinfo=CN)
DUE = '2026-12-01'
TODAY = '2026-12-02'
NOTICE = '该字段T日晚间更新的T日规模仅供参考，以T+1日早间更新的T日规模为准'


def sse_row(code, day=DUE, size='123.45'):
    return dict(STAT_DATE=day, SEC_CODE=code, SEC_NAME='合成ETF', TOT_VOL=size)


def sz_row(code, size='1,234.5678'):
    return dict(sys_key=f"<a href='https://example.invalid/?code={code}'><u>{code}</u></a>",
                jjjcurl='<a><u>合成ETF</u></a>', jjlb='ETF', dqgm=f'<a>{size}</a>')


class Feed:
    def __init__(self, *, actual=DUE, sse_day=DUE, page_day=TODAY, notice=NOTICE):
        self.requests = []
        self.actual, self.sse_day, self.page_day, self.notice = actual, sse_day, page_day, notice
        self.mutate = lambda host, page, obj: obj
        self.url_mutate = lambda url: url
        # Include extra market-wide rows to prove projection rather than a count-only check.
        scope = c.member_scope(TODAY)
        self.sh = [sse_row(k, sse_day) for k in sorted(scope['SSE'])] + [sse_row('510999', sse_day)]
        self.sz = [sz_row(k) for k in sorted(scope['SZSE'])] + [sz_row('159999')]

    def __call__(self, req, timeout):
        self.requests.append((req, timeout))
        assert req.get_method() == 'GET' and timeout > 0
        assert not ({'authorization', 'x-auth-key', 'x-auth-email', 'cookie'} &
                    {k.lower() for k, _ in req.header_items()})
        u = urlsplit(req.full_url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        page = int(q.get('PAGENO', '1'))
        if u.hostname == 'etf.peekabo.cc':
            start = date.fromisoformat(q['from'])
            days = [start + timedelta(days=i) for i in range(int(q['limit']))]
            obj = dict(market='CN_A', **{'from': q['from']}, count=len(days), sessions=[
                dict(market='CN_A', trade_date=d.isoformat(), is_open=int(d.weekday() < 5)) for d in days])
        elif u.hostname == 'query.sse.com.cn':
            assert q == {'STAT_DATE': self.sse_day, 'sqlId': c.SSE_QUERY, 'isPagination': 'true',
                         'pageHelp.pageSize': '2000', 'pageHelp.pageNo': '1', 'pageHelp.beginPage': '1',
                         'pageHelp.cacheSize': '1', 'pageHelp.endPage': '1'}
            obj = dict(sqlId=c.SSE_QUERY, result=self.sh,
                       pageHelp=dict(total=len(self.sh), pageSize=2000, pageNo=1, pageCount=1, data=self.sh))
        elif u.hostname == 'fund.szse.cn':
            assert q == {'SHOWTYPE': 'JSON', 'CATALOGID': '1000_lf', 'TABKEY': 'tab1',
                         'selectJjlb': 'ETF', 'PAGENO': str(page)}
            size = 20
            obj = [dict(metadata=dict(catalogid='1000_lf', tabkey='tab1', pageno=page,
                                     pagecount=(len(self.sz) + size - 1) // size, pagesize=size,
                                     recordcount=len(self.sz), subname=self.page_day,
                                     cols={'dqgm': f'当前规模<br>（万份）<span>{self.notice}</span><br>（{self.actual}）'}),
                        data=self.sz[(page-1)*size:page*size], error=None),
                   dict(metadata=dict(catalogid='1000_lf', tabkey='tab2'), data=[], error=None)]
        else:
            raise AssertionError('unexpected network target')
        obj = self.mutate(u.hostname, page, obj)
        return self.url_mutate(req.full_url), obj if isinstance(obj, bytes) else json.dumps(obj).encode()


class CollectionTest(unittest.TestCase):
    def setUp(self):
        self.network = patch('socket.create_connection', side_effect=AssertionError('real networking forbidden'))
        self.network.start()
        self.addCleanup(self.network.stop)

    def collect(self, feed=None, now=NOW, **kwargs):
        return c.collect(now, c.Budget(150), feed or Feed(), **kwargs)

    def test_package_and_direct_help(self):
        for args in (['-m', 'scripts.collect_etf_exchange_shares'], [str(ROOT / 'scripts/collect_etf_exchange_shares.py')]):
            result = subprocess.run([str(Path(sys.executable).resolve()), *args, '--help'],
                                    cwd=ROOT, capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('--apply', result.stdout)

    def test_scope_uses_paused_policy_and_excludes_lofs(self):
        scope = c.member_scope(TODAY)
        self.assertEqual({s: len(v) for s, v in scope.items()}, {'SSE': 59, 'SZSE': 34})
        self.assertEqual({k for s in scope.values() for k, v in s.items() if v == 'observation'},
                         {'159663', '159723', '515170', '563230'})
        self.assertEqual(scope['SSE']['512980'], 'formal')
        self.assertEqual(scope['SZSE']['159227'], 'formal')
        self.assertTrue({'162411', '164824', '588200', '159949'}.isdisjoint(scope['SZSE'].keys() | scope['SSE'].keys()))

    def test_default_uses_disclosure_day_and_separate_report_day(self):
        batch, errors = self.collect()
        self.assertEqual(errors, {})
        self.assertEqual(len(batch.rows), 93)
        self.assertEqual({r.source: (r.actual_date, r.report_date, r.status, r.shares) for r in batch.rows},
                         {'SSE': (DUE, DUE, 'daily_published', 1234500),
                          'SZSE': (DUE, TODAY, 'next_session_window_elapsed', 12345678)})
        self.assertEqual(len(batch.pages['SZSE']), 2)
        self.assertEqual(len(batch.pages['SSE']), 1)

    def test_all_40_sz_pages_are_collected_in_order(self):
        feed = Feed()
        feed.sz.extend(sz_row(str(i)) for i in range(150000, 150000 + 781 - len(feed.sz)))
        batch, errors = self.collect(feed)
        self.assertEqual(errors, {})
        self.assertEqual([p.number for p in batch.pages['SZSE']], list(range(1, 41)))
        self.assertEqual(len(batch.rows), 93)

    def test_today_shares_are_provisional_and_dates_can_differ(self):
        batch, errors = self.collect(Feed(actual=TODAY))
        self.assertEqual(errors, {})
        self.assertEqual({r.source: (r.actual_date, r.status) for r in batch.rows},
                         {'SSE': (DUE, 'daily_published'), 'SZSE': (TODAY, 'provisional')})
        sz = next(r for r in batch.rows if r.source == 'SZSE')
        self.assertEqual(sz.confirmation_window, '2026-12-03T09:10:00+08:00')

    def test_before_0910_due_uses_last_mature_session(self):
        now = datetime(2026, 11, 30, 9, 9, 59, tzinfo=CN)
        batch, errors = self.collect(Feed(actual='2026-11-27', sse_day='2026-11-26', page_day='2026-11-30'), now)
        self.assertEqual(errors, {})
        self.assertEqual({r.source: (r.actual_date, r.status) for r in batch.rows},
                         {'SSE': ('2026-11-26', 'daily_published'), 'SZSE': ('2026-11-27', 'provisional')})
        batch, errors = self.collect(Feed(actual='2026-11-27', sse_day='2026-11-27', page_day='2026-11-30'),
                                     now + timedelta(seconds=1))
        self.assertEqual(errors, {})
        self.assertTrue(any(r.status == 'next_session_window_elapsed' for r in batch.rows))

    def test_elapsed_clock_without_official_notice_stays_provisional(self):
        batch, errors = self.collect(Feed(notice=''))
        self.assertEqual(errors, {})
        self.assertEqual({r.status for r in batch.rows if r.source == 'SZSE'}, {'provisional'})

    def test_stale_sz_leaves_independent_exact_sse(self):
        batch, errors = self.collect(Feed(actual='2026-11-30'))
        self.assertEqual({r.source for r in batch.rows}, {'SSE'})
        self.assertIn(DUE, errors['SZSE'])

    def test_explicit_date_exact_for_both_or_sse_only(self):
        batch, errors = self.collect(requested=DUE)
        self.assertEqual(errors, {})
        self.assertEqual({r.actual_date for r in batch.rows}, {DUE})
        batch, errors = self.collect(Feed(actual=TODAY), requested=DUE)
        self.assertIn(DUE, errors['SZSE'])
        self.assertEqual({r.source for r in batch.rows}, {'SSE'})
        feed = Feed(sse_day='2026-11-23')
        batch, errors = self.collect(feed, requested='2026-11-23', sse_only=True)
        self.assertEqual(errors, {})
        self.assertEqual({r.actual_date for r in batch.rows}, {'2026-11-23'})
        self.assertEqual([urlsplit(r.full_url).hostname for r, _ in feed.requests],
                         ['etf.peekabo.cc', 'query.sse.com.cn'])

    def test_sse_missing_member_no_zero_fill(self):
        feed = Feed()
        dropped = feed.sh.pop(0)['SEC_CODE']
        batch, errors = self.collect(feed)
        self.assertIn(dropped, errors['SSE'])
        self.assertEqual({r.source for r in batch.rows}, {'SZSE'})

    def test_sz_page_mutations_fail_source(self):
        changes = [lambda x: x[0]['metadata'].update(pageno=1),
                   lambda x: x[0]['metadata'].update(recordcount=36),
                   lambda x: x[0]['metadata'].update(subname='2026-12-01'),
                   lambda x: x[0]['metadata']['cols'].update(dqgm=f'（万份）{NOTICE}（2026-12-02）'),
                   lambda x: x[0]['data'][0].update(jjlb='LOF'),
                   lambda x: x[0]['data'][0].update(sys_key=sz_row('159201')['sys_key']),
                   lambda x: x[0]['data'][0].update(dqgm='<a>1.00001</a>'),
                   lambda x: x[0]['data'].pop()]
        for mutate in changes:
            with self.subTest(mutate=mutate):
                feed = Feed()
                def change(host, page, obj):
                    if host == 'fund.szse.cn' and page == 2:
                        mutate(obj)
                    return obj
                feed.mutate = change
                batch, errors = self.collect(feed)
                self.assertIn('SZSE', errors)
                self.assertEqual({r.source for r in batch.rows}, {'SSE'})

    def test_strict_json_and_bound_response_url(self):
        feed = Feed()
        feed.mutate = lambda host, page, obj: (b'{"result":[],"result":[]}' if 'sse.com.cn' in host else obj)
        _, errors = self.collect(feed)
        self.assertIn('duplicate JSON', errors['SSE'])
        for suffix in ('&PAGENO=1', '&TABKEY=tab2', '#x'):
            feed = Feed()
            feed.url_mutate = lambda url: url + suffix if 'PAGENO=2' in url else url
            _, errors = self.collect(feed)
            self.assertIn('response URL', errors['SZSE'])

    def test_calendar_need_not_extend_beyond_confirmed_sessions(self):
        feed = Feed()
        def truncate(host, page, obj):
            if host == 'etf.peekabo.cc':
                obj['sessions'] = [r for r in obj['sessions'] if r['trade_date'] <= TODAY]
                obj['count'] = len(obj['sessions'])
            return obj
        feed.mutate = truncate
        batch, errors = self.collect(feed)
        self.assertEqual(errors, {})
        self.assertEqual(len(batch.rows), 93)
        feed.actual = TODAY
        batch, errors = self.collect(feed)
        self.assertEqual(errors, {})
        self.assertEqual({(r.status, r.confirmation_window) for r in batch.rows if r.source == 'SZSE'},
                         {('provisional', None)})

    def test_calendar_gap_and_explicit_closed_fail_before_exchange(self):
        feed = Feed()
        def mutate(host, page, obj):
            if host == 'etf.peekabo.cc':
                obj['sessions'].pop(2)
                obj['count'] -= 1
            return obj
        feed.mutate = mutate
        with self.assertRaisesRegex(c.CollectionError, 'calendar'):
            self.collect(feed)
        self.assertEqual(len(feed.requests), 1)
        feed = Feed()
        with self.assertRaisesRegex(c.CollectionError, 'open session'):
            self.collect(feed, requested='2026-11-29')
        self.assertEqual(len(feed.requests), 1)

    def test_budget_is_shared_across_pages(self):
        feed = Feed()
        clock = [0]
        def transport(req, timeout):
            result = feed(req, timeout)
            clock[0] += 2
            return result
        batch, errors = c.collect(NOW, c.Budget(7, monotonic=lambda: clock[0]), transport)
        self.assertEqual({r.source for r in batch.rows}, {'SSE'})
        self.assertIn('deadline', errors['SZSE'])
        self.assertEqual([timeout for _, timeout in feed.requests], [7, 5, 3, 1])


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch('socket.create_connection', side_effect=AssertionError('real networking forbidden')).start()
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript((ROOT / 'migrations/0025_etf_exchange_share_observations.sql').read_text())
        self.commands = []
        self.batch, _ = c.collect(NOW, c.Budget(), Feed())

    def query(self, sql, params):
        self.commands.append((sql, params))
        return [dict(r) for r in self.db.execute(sql, params).fetchall()]

    def test_append_exact_readback_replay_and_later_revision(self):
        batch_id = c.archive(self.batch, self.query)
        self.assertEqual(batch_id, c.archive(self.batch, self.query))
        self.assertEqual(self.db.execute('SELECT count(*) FROM etf_exchange_share_observations').fetchone()[0], 93)
        self.assertEqual(len([q for q, p in self.commands if 'INSERT' in q]), 2)
        sql, params = self.commands[0]
        self.assertIn('json_each(?)', sql)
        self.assertLess(len(params[0].encode()), 100_000)
        self.assertNotIn('159663', sql)
        revision, _ = c.collect(NOW + timedelta(seconds=1), c.Budget(), Feed(notice=''))
        self.assertNotEqual(batch_id, c.archive(revision, self.query))
        self.assertEqual(self.db.execute('SELECT count(*) FROM etf_exchange_share_observations').fetchone()[0], 186)
        result = self.db.execute('SELECT status, batch_id FROM etf_exchange_share_latest WHERE code = ?', ('159663',)).fetchone()
        self.assertEqual(tuple(result), ('next_session_window_elapsed', batch_id))
        self.assertEqual(self.db.execute("SELECT count(DISTINCT page_sha256) FROM etf_exchange_share_observations WHERE source='SZSE' AND batch_id=?", (batch_id,)).fetchone()[0], 2)

    def test_readback_detects_type_value_and_membership_drift(self):
        for transform in (lambda rs: rs[:-1], lambda rs: rs + rs[:1],
                          lambda rs: [dict(rs[0], shares=True), *rs[1:]],
                          lambda rs: [dict(rs[0], shares=1), *rs[1:]],
                          lambda rs: [dict(rs[0], code='000000'), *rs[1:]]):
            def bad_query(sql, params):
                result = self.query(sql, params)
                return transform(result) if sql.lstrip().startswith('SELECT') and result else result
            with self.subTest(transform=transform), self.assertRaisesRegex(c.CollectionError, 'readback'):
                c.archive(self.batch, bad_query)

    def test_statement_failure_is_atomic(self):
        wrong = replace(self.batch.rows[-1], shares=-1)
        forged = replace(self.batch, rows=self.batch.rows[:-1] + (wrong,))
        with self.assertRaises((sqlite3.IntegrityError, c.CollectionError)):
            c.archive(forged, self.query)
        self.assertEqual(self.db.execute('SELECT count(*) FROM etf_exchange_share_observations').fetchone()[0], 0)

    def test_readback_rejects_extra_row_after_short_final_page(self):
        def bad_query(sql, params):
            result = self.query(sql, params)
            if sql.lstrip().startswith('SELECT') and params[1] == len(self.batch.rows):
                return [{'unexpected': 'extra'}]
            return result
        with self.assertRaisesRegex(c.CollectionError, 'readback'):
            c.archive(self.batch, bad_query)

    def test_main_dry_run_never_configures_d1(self):
        with redirect_stdout(io.StringIO()) as output, patch.object(c, 'load_d1', side_effect=AssertionError('D1 configured')):
            self.assertEqual(c.main([], now=NOW, get=Feed()), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report['sources']['SSE']['expected'], 59)
        self.assertEqual(report['sources']['SZSE']['actual_date'], DUE)
        self.assertEqual(report['sources']['SZSE']['report_date'], TODAY)
        self.assertEqual(report['write'], 'dry_run')

    def test_main_partial_apply_reports_nonzero_after_full_source_readback(self):
        feed = Feed()
        feed.sz.pop(0)
        with redirect_stdout(io.StringIO()) as output, patch.object(c, 'load_d1', return_value=self.query):
            self.assertEqual(c.main(['--apply'], now=NOW, get=feed), 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report['sources']['SZSE']['result'], 'FAIL')
        self.assertEqual(report['write'], 'verified')
        self.assertEqual(self.db.execute('SELECT count(*) FROM etf_exchange_share_observations').fetchone()[0], 59)

    def test_main_both_sources_fail_without_configuring_d1(self):
        feed = Feed(actual='2026-11-30')
        feed.sh.clear()
        with redirect_stdout(io.StringIO()) as output, patch.object(c, 'load_d1', side_effect=AssertionError('D1 configured')):
            self.assertEqual(c.main(['--apply'], now=NOW, get=feed), 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report['expected_date'], DUE)
        self.assertEqual(report['write'], 'not_attempted')
        self.assertIn('zero rows', report['sources']['SSE']['error'])
        self.assertIn('stale', report['sources']['SZSE']['error'])

    def test_d1_reads_mock_config_and_uses_fixed_host_and_bound_params(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory)
            g, a, w = (p / s for s in ('global.env', 'pages.env', 'wrangler.toml'))
            g.write_text('export CLOUDFLARE_API_KEY="synthetic-key"\nCLOUDFLARE_EMAIL=demo@example.invalid\n')
            a.write_text('CLOUDFLARE_API_TOKEN=unused\nCLOUDFLARE_ACCOUNT_ID=' + '1' * 32 + '\n')
            w.write_text('[[d1_databases]]\nbinding="DB"\ndatabase_name="etf-compass-auth"\ndatabase_id="12345678-1234-1234-1234-123456789abc"\n')
            g.chmod(0o600)
            a.chmod(0o600)
            def mock_rest(req, timeout):
                self.assertEqual(req.get_method(), 'POST')
                self.assertEqual(req.full_url, f'https://api.cloudflare.com/client/v4/accounts/{"1"*32}/d1/database/12345678-1234-1234-1234-123456789abc/query')
                self.assertEqual(req.get_header('X-auth-key'), 'synthetic-key')
                self.assertEqual(req.get_header('X-auth-email'), 'demo@example.invalid')
                self.assertEqual(json.loads(req.data), {'sql': 'SELECT ?', 'params': ['sample']})
                return req.full_url, b'{"success":true,"errors":[],"result":[{"success":true,"results":[{"sample":1}]}]}'
            sink = c.load_d1(c.Budget(), mock_rest, account=None, env={}, wrangler=w, global_env=g, pages_env=a)
            self.assertEqual(sink('SELECT ?', ['sample']), [{'sample': 1}])
            a.chmod(0o644)
            with self.assertRaisesRegex(c.CollectionError, 'protected'):
                c.load_d1(c.Budget(), mock_rest, account=None, env={}, wrangler=w, global_env=g, pages_env=a)

    def test_freeze_and_replay_revalidates_evidence_without_network(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'batch.json'
            c.save_batch(self.batch, {}, path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            replay, errors = c.replay_batch(path, c.Budget())
            self.assertEqual(errors, {})
            self.assertEqual(replay, self.batch)
            self.assertEqual(c.archive(replay, self.query), c.archive(self.batch, self.query))
            with self.assertRaisesRegex(c.CollectionError, 'exists'):
                c.save_batch(self.batch, {}, path)
            good = path.read_bytes()
            record = json.loads(good)
            record['pages'][-1]['sha256'] = '0' * 64
            path.write_text(json.dumps(record))
            with self.assertRaisesRegex(c.CollectionError, 'digest'):
                c.replay_batch(path, c.Budget())
            record = json.loads(good)
            record['pages'][-1]['url'] += '&PAGENO=2'
            path.write_text(json.dumps(record))
            with self.assertRaisesRegex(c.CollectionError, 'frozen evidence'):
                c.replay_batch(path, c.Budget())

    def test_replay_of_partial_batch_never_backfills_failed_source(self):
        feed = Feed()
        feed.sz.pop(0)
        batch, failures = c.collect(NOW, c.Budget(), feed)
        self.assertEqual({r.source for r in batch.rows}, {'SSE'})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'batch.json'
            c.save_batch(batch, failures, path)
            replay, errors = c.replay_batch(path, c.Budget())
            self.assertEqual(replay, batch)
            self.assertEqual(errors, failures)
