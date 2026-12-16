"""腾讯 newfqkline 的 `day` 键准入（仅限 TENCENT_NO_EXRIGHTS_CODES）。全 mock，不碰网络。

契约：
- 只有 159723 / 563230 / 515170 可以把 `day` 键当作无除权序列；其它代码一律拒绝。
- 显式 `qfqday` 键始终按复权处理（来源标记 tencent-qfqday）。
- 确定性错误（状态、身份、缺键、空结果）直接抛出，不重试；传输错误与 WAF 才回退主机。
- 旧 fqkline 路径对 `day` 键的严格拒绝保持不变；159949 的东财准入保持不变（腾讯 day 键对 159949 另行准入，东财仍作为后备）。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import urllib.request
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load_modules():
    scripts_dir = str(ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import formal_etf_pool as pool  # noqa: E402
    spec = importlib.util.spec_from_file_location("bar_cache_newfq_test", ROOT / "scripts" / "update_a_share_bar_cache.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return pool, mod


POOL, U = _load_modules()

DAY_ROWS = [
    ["2026-12-11", "0.860", "0.856", "0.861", "0.846", "1557909", {}, "1.00"],
    ["2026-12-14", "0.864", "0.859", "0.872", "0.847", "1253488", {}, "1.00"],
    ["2026-12-15", "0.851", "0.856", "0.862", "0.842", "1066318", {}, "1.00"],
]


class _FakeResponse:
    def __init__(self, url: str, body: bytes):
        self._url, self._body = url, body

    def geturl(self) -> str:
        return self._url

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _payload(symbol: str, node: dict, code: int = 0) -> bytes:
    return json.dumps({"code": code, "msg": "", "data": {symbol: node}}).encode("utf-8")


def _install(monkeypatch, symbol: str, node: dict, code: int = 0):
    """Every request returns the same payload; returns the list of requested URLs."""
    calls: list[str] = []

    def fake_urlopen(request, timeout=None):
        url = request.full_url
        calls.append(url)
        return _FakeResponse(url, _payload(symbol, node, code))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(U.time, "sleep", lambda _s: None)
    monkeypatch.setattr(U, "_TENCENT_BLOCKED_HOSTS", set())
    return calls


def _install_bodies(monkeypatch, bodies_by_host: dict):
    """Per-host bodies; a value that is an Exception is raised instead."""
    calls: list[str] = []

    def fake_urlopen(request, timeout=None):
        url = request.full_url
        host = url.split("/")[2]
        calls.append(url)
        body = bodies_by_host[host]
        if isinstance(body, Exception):
            raise body
        return _FakeResponse(url, body)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(U.time, "sleep", lambda _s: None)
    monkeypatch.setattr(U, "_TENCENT_BLOCKED_HOSTS", set())
    return calls


def test_sources_admit_day_label_only_for_scoped_codes():
    for code in ("159723", "563230", "515170", "159949"):
        assert "tencent-day-no-exrights" in POOL.qfq_sources(code), code
    for code in ("510300", "159663", "588200"):
        assert "tencent-day-no-exrights" not in POOL.qfq_sources(code), code


def test_eastmoney_admission_for_159949_is_unchanged():
    assert "eastmoney-qfq" in POOL.qfq_sources("159949")
    assert "eastmoney-qfq" not in POOL.qfq_sources("563230")


def test_day_key_is_accepted_for_admitted_code(monkeypatch):
    calls = _install(monkeypatch, "sh563230", {"day": DAY_ROWS})
    rows = U.fetch_tencent_newfq_history({"code": "563230", "market": "XSHG"}, 3)
    assert calls[0] == "https://web.ifzq.gtimg.cn/appstock/app/newfqkline/get?param=sh563230,day,,,3,qfq"
    assert [r["trade_date"] for r in rows] == ["2026-12-11", "2026-12-14", "2026-12-15"]
    assert all(r["source"] == "tencent-day-no-exrights" and r["adjustment"] == "qfq" for r in rows)
    last = rows[-1]
    assert last["open"] == pytest.approx(0.851)
    assert last["close"] == pytest.approx(0.856)
    assert last["high"] == pytest.approx(0.862)
    assert last["low"] == pytest.approx(0.842)
    assert rows[0]["volume"] == pytest.approx(1557909)


def test_explicit_qfqday_is_labelled_adjusted(monkeypatch):
    _install(monkeypatch, "sz159723", {"qfqday": DAY_ROWS})
    rows = U.fetch_tencent_newfq_history({"code": "159723", "market": "XSHE"}, 3)
    assert rows and all(r["source"] == "tencent-qfqday" for r in rows)


def test_day_key_rejected_for_non_admitted_code(monkeypatch):
    _install(monkeypatch, "sh510300", {"day": DAY_ROWS})
    with pytest.raises(ValueError):
        U.fetch_tencent_newfq_history({"code": "510300", "market": "XSHG"}, 3)


def test_exchange_mismatch_rejected(monkeypatch):
    _install(monkeypatch, "sh563230", {"day": DAY_ROWS})
    with pytest.raises(ValueError):
        U.fetch_tencent_newfq_history({"code": "563230", "market": "XSHE"}, 3)


def test_identity_mismatch_rejected_without_retry(monkeypatch):
    calls = _install(monkeypatch, "sh563230", {"day": DAY_ROWS})
    with pytest.raises(RuntimeError, match="identity"):
        U.fetch_tencent_newfq_history({"code": "515170", "market": "XSHG"}, 3)
    assert len(calls) == 1  # deterministic content error: no retry, no host fallback


def test_missing_both_keys_rejected(monkeypatch):
    _install(monkeypatch, "sh515170", {"qt": {}})
    with pytest.raises(RuntimeError, match="neither"):
        U.fetch_tencent_newfq_history({"code": "515170", "market": "XSHG"}, 3)


def test_status_error_rejected_without_retry(monkeypatch):
    calls = _install(monkeypatch, "sh515170", {"day": DAY_ROWS}, code=1)
    with pytest.raises(RuntimeError, match="status"):
        U.fetch_tencent_newfq_history({"code": "515170", "market": "XSHG"}, 3)
    assert len(calls) == 1


def test_empty_day_rows_raise_instead_of_returning_empty(monkeypatch):
    calls = _install(monkeypatch, "sh515170", {"day": []})
    with pytest.raises(RuntimeError, match="no bars"):
        U.fetch_tencent_newfq_history({"code": "515170", "market": "XSHG"}, 3)
    assert len(calls) == 1


def test_waf_body_falls_back_to_second_host(monkeypatch):
    waf = b'<html><script>location.href="https://waf.tencent.com/501page.html?u=x";</script></html>'
    calls = _install_bodies(monkeypatch, {
        "web.ifzq.gtimg.cn": waf,
        "ifzq.gtimg.cn": _payload("sh515170", {"day": DAY_ROWS}),
    })
    rows = U.fetch_tencent_newfq_history({"code": "515170", "market": "XSHG"}, 3)
    assert rows and rows[-1]["source"] == "tencent-day-no-exrights"
    assert calls[0].startswith("https://web.ifzq.gtimg.cn/") and calls[1].startswith("https://ifzq.gtimg.cn/")
    assert "web.ifzq.gtimg.cn" in U._TENCENT_BLOCKED_HOSTS


def test_waf_status_falls_back_to_second_host(monkeypatch):
    import urllib.error
    err = urllib.error.HTTPError("https://web.ifzq.gtimg.cn/", 501, "WAF", {}, None)
    calls = _install_bodies(monkeypatch, {
        "web.ifzq.gtimg.cn": err,
        "ifzq.gtimg.cn": _payload("sh515170", {"day": DAY_ROWS}),
    })
    rows = U.fetch_tencent_newfq_history({"code": "515170", "market": "XSHG"}, 3)
    assert rows
    assert len(calls) == 2


def test_both_hosts_blocked_raises(monkeypatch):
    waf = b'<html>waf.tencent.com/501page.html</html>'
    _install_bodies(monkeypatch, {"web.ifzq.gtimg.cn": waf, "ifzq.gtimg.cn": waf})
    with pytest.raises(RuntimeError):
        U.fetch_tencent_newfq_history({"code": "515170", "market": "XSHG"}, 3)


def test_legacy_fqkline_still_rejects_day_key(monkeypatch):
    _install(monkeypatch, "sh563230", {"day": DAY_ROWS})
    with pytest.raises(RuntimeError, match="no qfqday evidence"):
        U.fetch_tencent_history({"code": "563230", "market": "XSHG"}, 3)


def _synthetic_weekdays(end: str, n: int) -> list[str]:
    days, cur = [], date.fromisoformat(end)
    while len(days) < n:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur -= timedelta(days=1)
    return sorted(days)


def test_verified_chain_reaches_newfq_after_other_providers_fail(monkeypatch):
    days = _synthetic_weekdays("2026-12-15", 30)
    rows = [[d, "0.800", "0.801", "0.805", "0.795", "1000000", {}] for d in days]
    _install(monkeypatch, "sz159723", {"day": rows})

    def boom(*_a, **_k):
        raise RuntimeError("simulated outage")

    monkeypatch.setattr(U, "fetch_tencent_history", boom)
    monkeypatch.setattr(U, "fetch_intake_iwencai", boom)
    monkeypatch.setattr(U, "fetch_cf_baostock_history", boom)
    monkeypatch.setattr(U, "fetch_baostock_history", boom)
    bars, source = U.fetch_verified_history({"code": "159723", "market": "XSHE"}, 26, end="2026-12-15")
    assert source == "tencent-day-no-exrights"
    assert bars[-1]["trade_date"] == "2026-12-15"
