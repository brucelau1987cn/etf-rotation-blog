"""Mock-based tests for build_us_insider_ownership.py — no live SEC requests."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_us_insider_ownership as ownership_builder  # noqa: E402
from build_us_insider_ownership import (  # noqa: E402
    CODE_LABEL,
    UNIVERSE,
    build_payload,
    fetch_insider_trades,
    fetch_institution_holdings,
    normalize_issuer,
    parse_13f_all,
    parse_form4,
    ticker_to_cik,
    main,
)

F4_FIXTURE = ROOT / "tests/fixtures/sec/form4.xml"
F13F_FIXTURE = ROOT / "tests/fixtures/sec/brk-13f.xml"


class FakeClient:
    def __init__(self, routes):
        self.routes = routes

    def get(self, url, retries=3):
        for key, body in self.routes.items():
            if key in url:
                return body if isinstance(body, bytes) else body.encode()
        raise AssertionError(f"unmocked url: {url}")


def test_ticker_to_cik_parses_and_zero_pads():
    data = {
        "0": {"ticker": "AAPL", "cik_str": 320193},
        "1": {"ticker": "MSFT", "cik_str": 789019},
    }
    client = FakeClient({"company_tickers.json": json.dumps(data)})
    cik_map = ticker_to_cik(client)
    assert cik_map["AAPL"] == "0000320193"
    assert cik_map["MSFT"] == "0000789019"


def test_parse_form4_extracts_insider_trade():
    xml = F4_FIXTURE.read_bytes()
    rows = parse_form4(xml)
    assert len(rows) == 1
    row = rows[0]
    assert row["owner_name"] == "Newstead Jennifer"
    assert row["title"] == "SVP, GC and Secretary"
    assert row["symbol"] == "AAPL"
    assert row["code"] == "S"
    assert row["code_label"] == "卖出"
    assert row["shares"] == "1439"
    assert row["price"] == "307.49"
    assert row["date"] == "2026-08-18"
    assert row["shares_after"] == "38668"


def test_fetch_insider_trades_uses_atom_then_form4():
    atom = (
        '<?xml version="1.0"?><feed><entry>'
        "<accession-number>0001140361-26-033928</accession-number>"
        "</entry></feed>"
    )
    index_html = (
        '<html><a href="/Archives/edgar/data/320193/000114036126033928/'
        'xslF345X06/form4.xml">render</a>'
        '<a href="/Archives/edgar/data/320193/000114036126033928/form4.xml">body</a></html>'
    )
    f4 = F4_FIXTURE.read_bytes()
    client = FakeClient({
        "browse-edgar": atom,
        "index.htm": index_html,
        "form4.xml": f4,
    })
    trades = fetch_insider_trades(client, "0000320193")
    assert len(trades) == 1
    assert trades[0]["symbol"] == "AAPL"
    assert trades[0]["code"] == "S"


@pytest.mark.parametrize("limit,expected_limit,expected_count", [
    (None, 5, 10), (1, 1, 10), (7, 7, 10), (11, 11, 20), (101, 101, 500),
])
def test_fetch_insider_trades_uses_valid_sec_count_and_bounds_filing_downloads(
    monkeypatch, limit, expected_limit, expected_count
):
    import io
    import urllib.error
    from urllib.parse import parse_qs, urlsplit

    calls = []
    accessions = [f"0001140361-26-{i:06d}" for i in range(expected_count)]

    def sec_transport(request, timeout):
        url = request.full_url
        calls.append(url)
        if "browse-edgar" in url:
            count = int(parse_qs(urlsplit(url).query)["count"][0])
            if count not in (*range(10, 101, 10), 500):
                raise urllib.error.HTTPError(
                    url, 400, f"Invalid count, Received: {count}", {}, None
                )
            assert count == expected_count
            return io.BytesIO(("<feed>" + "".join(
                f"<entry><accession-number>{acc}</accession-number></entry>"
                for acc in accessions
            ) + "</feed>").encode())
        if url.endswith("-index.htm"):
            return io.BytesIO(b'<a href="/Archives/test/form4.xml">body</a>')
        assert url == "https://www.sec.gov/Archives/test/form4.xml"
        return io.BytesIO(F4_FIXTURE.read_bytes())

    monkeypatch.setattr(ownership_builder.urllib.request, "urlopen", sec_transport)
    monkeypatch.setattr(ownership_builder, "MIN_INTERVAL", 0)
    kwargs = {} if limit is None else {"limit": limit}
    trades = fetch_insider_trades(ownership_builder.SecClient(), "0000320193", **kwargs)

    assert len(trades) == expected_limit
    assert all(row["symbol"] == "AAPL" for row in trades)
    expected_indexes = [
        f"https://www.sec.gov/Archives/edgar/data/320193/"
        f"{acc.replace('-', '')}/{acc}-index.htm"
        for acc in accessions[:expected_limit]
    ]
    assert calls[1::2] == expected_indexes
    assert len(calls) == 1 + 2 * expected_limit


def test_fetch_insider_trades_skips_xsl_render_copy():
    atom = (
        '<?xml version="1.0"?><feed><entry>'
        "<accession-number>0001310264-26-000008</accession-number>"
        "</entry></feed>"
    )
    index_html = (
        '<html><a href="/Archives/edgar/data/1045810/000131026426000008/'
        'xslF345X06/wk-form4_1786569187.xml">render</a>'
        '<a href="/Archives/edgar/data/1045810/000131026426000008/'
        'wk-form4_1786569187.xml">body</a></html>'
    )
    f4 = F4_FIXTURE.read_bytes()
    client = FakeClient({
        "browse-edgar": atom,
        "index.htm": index_html,
        "wk-form4_1786569187.xml": f4,
    })
    trades = fetch_insider_trades(client, "0001045810")
    assert len(trades) == 1


def test_code_label_covers_buy_and_sell():
    assert CODE_LABEL["P"] == "买入"
    assert CODE_LABEL["S"] == "卖出"
    assert CODE_LABEL["M"] == "期权行权"


def test_blackrock_uses_current_13f_filer_cik():
    # BlackRock, Inc. files 13F-HR under 0002012383 since 2026; the legacy
    # 0001364742 CIK's latest 13F-HR is the 2024-06-30 period.
    assert ownership_builder.INSTITUTIONS["BlackRock"] == "0002012383"


def test_vanguard_holdings_use_current_13f_filers():
    # Vanguard Group files only 13F-NT since 2026; holdings are reported by
    # Vanguard Capital Management and Vanguard Portfolio Management.
    assert "Vanguard Group" not in ownership_builder.INSTITUTIONS
    assert ownership_builder.INSTITUTIONS["Vanguard Capital Mgmt"] == "0002100119"
    assert ownership_builder.INSTITUTIONS["Vanguard Portfolio Mgmt"] == "0002100121"


def test_user_agent_uses_dedicated_sec_contact():
    assert "hermes@bsh.edu.pl" in ownership_builder.USER_AGENT
    assert "@gmail.com" not in ownership_builder.USER_AGENT


def test_universe_is_expected_mag7_and_themes():
    assert "NVDA" in UNIVERSE
    assert "COIN" in UNIVERSE
    assert "PLTR" in UNIVERSE
    assert len(UNIVERSE) >= 10


def test_normalize_issuer_strips_punctuation_and_suffixes():
    assert normalize_issuer("Apple Inc.") == "APPLE"
    assert normalize_issuer("APPLE INC") == "APPLE"
    assert normalize_issuer("Meta Platforms, Inc.") == "META PLATFORMS"
    assert normalize_issuer("Alphabet Inc CL A") == "ALPHABET"
    assert normalize_issuer("NVIDIA CORP") == "NVIDIA"
    assert normalize_issuer("AAPL") == "AAPL"


def test_parse_13f_all_parses_every_holding_and_sums_duplicates():
    brk = F13F_FIXTURE.read_bytes()
    holdings = parse_13f_all(brk)
    assert "APPLE" in holdings
    # Berkshire splits AAPL across 12 sub-accounts; parse_13f_all sums them.
    assert holdings["APPLE"]["shares"] == 227917808
    assert holdings["APPLE"]["value_usd"] == 65950296923
    assert len(holdings) > 10  # Berkshire holds many positions


def test_fetch_institution_holdings_finds_targets():
    submissions = {
        "filings": {
            "recent": {
                "form": ["13F-HR", "10-Q", "10-K"],
                "accessionNumber": ["0001193125-26-352200", "x", "y"],
                "filingDate": ["2026-08-14", "x", "y"],
                "reportDate": ["2026-06-30", "x", "y"],
            }
        }
    }
    index_html = (
        '<html><a href="/Archives/edgar/data/1067983/000119312526352200/'
        'xslForm13F_X02/primary_doc.xml">p1</a>'
        '<a href="/Archives/edgar/data/1067983/000119312526352200/primary_doc.xml">p2</a>'
        '<a href="/Archives/edgar/data/1067983/000119312526352200/56757.xml">info</a></html>'
    )
    info_table = F13F_FIXTURE.read_bytes()
    client = FakeClient({
        "submissions": json.dumps(submissions),
        "index.htm": index_html,
        "56757.xml": info_table,
    })
    targets = {"AAPL": ["AAPL", "APPLE INC"]}
    out = fetch_institution_holdings(client, "Berkshire Hathaway", "0001067983", targets)
    assert "AAPL" in out
    assert out["AAPL"]["shares"] == 227917808
    assert out["AAPL"]["value_usd"] == 65950296923
    assert out["AAPL"]["period_ending"] == "2026-06-30"
    assert out["AAPL"]["filed_at"] == "2026-08-14"


def test_institution_failure_is_reported_in_errors_coverage_and_shadow_status(monkeypatch):
    company_map = {"AAPL": {"cik": "0000320193", "name": "Apple Inc."}}
    monkeypatch.setattr(
        "build_us_insider_ownership.fetch_insider_trades", lambda client, cik: []
    )

    def fail_institution(client, name, cik, targets):
        raise RuntimeError("SEC unavailable")

    monkeypatch.setattr(
        "build_us_insider_ownership.fetch_institution_holdings", fail_institution
    )
    payload = build_payload(
        FakeClient({}),
        company_map,
        universe=["AAPL"],
        institutions={"Broken Fund": "0000000001"},
    )

    assert payload["errors"] == [
        {
            "scope": "institution",
            "institution": "Broken Fund",
            "cik": "0000000001",
            "error": "RuntimeError: SEC unavailable",
        }
    ]
    assert payload["coverage"]["institutions"] == {
        "requested": 1,
        "succeeded": 0,
        "failed": 1,
    }
    assert payload["shadow_status"] == "degraded"


def test_complete_collection_has_ok_shadow_status(monkeypatch):
    company_map = {"AAPL": {"cik": "0000320193", "name": "Apple Inc."}}
    monkeypatch.setattr(
        "build_us_insider_ownership.fetch_insider_trades", lambda client, cik: []
    )
    monkeypatch.setattr(
        "build_us_insider_ownership.fetch_institution_holdings",
        lambda client, name, cik, targets: {},
    )
    payload = build_payload(
        FakeClient({}), company_map, universe=["AAPL"], institutions={"Fund": "1"}
    )
    assert payload["errors"] == []
    assert payload["coverage"]["institutions"]["failed"] == 0
    assert payload["shadow_status"] == "ok"


def test_main_writes_ownership_atomically_and_cleans_temp_on_replace_failure(tmp_path, monkeypatch):
    out = tmp_path / "us-insider-ownership.json"
    out.write_text("old payload\n", encoding="utf-8")
    monkeypatch.setattr("build_us_insider_ownership.OUT", out)
    monkeypatch.setattr("build_us_insider_ownership.ticker_to_company", lambda client: {})
    monkeypatch.setattr(
        "build_us_insider_ownership.build_payload",
        lambda client, company_map: {"stocks": {"AAPL": {}}, "marker": "new"},
    )
    fsync_calls = []
    real_fsync = ownership_builder.os.fsync

    def record_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(ownership_builder.os, "fsync", record_fsync)

    def fail_replace(source, destination):
        assert Path(source).parent == out.parent
        assert Path(destination) == out
        raise OSError("simulated replace failure")

    monkeypatch.setattr(ownership_builder.os, "replace", fail_replace)

    with pytest.raises(OSError, match="simulated replace failure"):
        main()

    assert out.read_text(encoding="utf-8") == "old payload\n"
    assert len(fsync_calls) == 1
    assert list(tmp_path.glob(f".{out.name}.*.tmp")) == []
