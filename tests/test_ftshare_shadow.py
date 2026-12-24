import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ftshare_shadow.py"


@pytest.fixture(autouse=True)
def block_network(monkeypatch):
    import socket
    import requests

    def blocked(*args, **kwargs):
        pytest.fail("network access in offline FTShare regression")

    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(requests.sessions.Session, "request", blocked)


def load_module():
    spec = importlib.util.spec_from_file_location("ftshare_shadow_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_data_as_of_gate_writes_stale_status_and_returns_shadow_exit(tmp_path):
    mod = load_module()
    output = tmp_path / "ftshare.json"
    result = mod.write_stale_input(
        output,
        actual="2026-09-11",
        expected="2026-09-14",
        generated_at="2026-09-14T17:00:00+08:00",
    )
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert result == 2
    assert payload["status"] == "stale_input"
    assert payload["data_as_of"] == "2026-09-11"
    assert payload["expected_data_as_of"] == "2026-09-14"
    assert payload["production_effect"] == "none"


def test_calendar_gate_skips_closed_day_before_freshness_check():
    mod = load_module()
    assert mod.shadow_calendar_gate("2026-09-13", lookup=lambda day: (False, "fixture")) == {
        "status": "skip", "trade_date": "2026-09-13", "calendar_source": "fixture",
    }
    assert mod.shadow_calendar_gate("2026-09-14", lookup=lambda day: (True, "fixture"))["status"] == "run"


class FakeSDK:
    def __init__(self, failures=None):
        self.failures = failures or set()

    def _result(self, method, rows):
        if method in self.failures:
            raise RuntimeError(f"{method} failed")
        return rows

    def stock_holders_number(self, **kwargs):
        symbol = kwargs["stock_code"]
        assert kwargs["all_pages"] is True
        assert kwargs["page_size"] == 200
        assert kwargs["max_pages"] == 100
        assert kwargs["raw"] is True
        return self._result("stock_holders_number", [{
            "code": 200,
            "data": {"pageNum": 1, "pageSize": 200, "total": 1, "pages": 1, "items": [{
                "stock_code": symbol,
                "publish_date": "2026-04-17",
                "report_date": "2025-12-31",
                "holder_num": 100,
                "holder_num_change_ratio": "-3.5",
                "ften_holder_ratio": "61.2",
            }]},
        }])

    def stock_float_holders(self, **kwargs):
        symbol = kwargs["stock_code"]
        assert kwargs["all_pages"] is True
        assert kwargs["page_size"] == 200
        assert kwargs["max_pages"] == 100
        assert kwargs["raw"] is True
        return self._result("stock_float_holders", [{
            "code": 200,
            "data": {"pageNum": 1, "pageSize": 200, "total": 1, "pages": 1, "items": [{
                "stock_code": symbol,
                "publish_date": "2026-03-31",
                "share_holding": "60.8",
                "fen_holders": [{"rank": 1, "shareholder_name": "中央汇金"}],
            }]},
        }])

    def limit_up_pool(self, **kwargs):
        return self._result("limit_up_pool", {"code": 200, "message": "success", "data": [{"symbol": "000001.XSHE"}] * 64})

    def limit_up_break_pool(self, **kwargs):
        return self._result("limit_up_break_pool", {"code": 200, "message": "success", "data": [{}] * 16})

    def limit_down_pool(self, **kwargs):
        return self._result("limit_down_pool", {"code": 200, "message": "success", "data": [{}] * 27})

    def auction_results(self, **kwargs):
        assert kwargs["all_pages"] is True
        assert kwargs["page_size"] == 200
        assert kwargs["max_pages"] == 100
        assert kwargs["raw"] is True
        pages = []
        for page in range(1, 28):
            size = 200 if page < 27 else 7
            pages.append({
                "code": 200,
                "message": "success",
                "data": {"pageNum": page, "pageSize": 200, "total": 5207, "pages": 27, "records": [{}] * size},
            })
        return self._result("auction_results", pages)


def test_create_retry_session_covers_server_errors(monkeypatch):
    mod = load_module()

    class FakeRetry:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeAdapter:
        def __init__(self, max_retries):
            self.max_retries = max_retries

    class FakeSession:
        def __init__(self):
            self.mounts = {}

        def mount(self, prefix, adapter):
            self.mounts[prefix] = adapter

    monkeypatch.setattr(mod, "Retry", FakeRetry)
    monkeypatch.setattr(mod, "HTTPAdapter", FakeAdapter)
    monkeypatch.setattr(mod.requests, "Session", FakeSession)
    session = mod.create_retry_session()
    retry = session.mounts["https://"].max_retries
    assert retry.kwargs["status_forcelist"] == [500, 502, 503, 504]
    assert retry.kwargs["backoff_factor"] == 1.0
    assert retry.kwargs["allowed_methods"] == frozenset({"GET", "POST"})


def test_retry_after_header_never_retries_429():
    mod = load_module()
    with mod.create_retry_session() as session:
        retry = session.get_adapter("https://").max_retries
        for method in ("GET", "POST"):
            assert retry.is_retry(method, 429, has_retry_after=True) is False
            assert retry.is_retry(method, 503, has_retry_after=True) is True


def test_collect_low_chip_uses_sdk_rows_and_marks_complete():
    mod = load_module()
    result = mod.collect_low_chip(FakeSDK(), ["000001.SZ"], sleep_seconds=0)
    assert result["holder_success"] == 1
    assert result["float_holder_success"] == 1
    assert result["items"]["000001.SZ"]["holder_history_count"] == 1
    assert result["items"]["000001.SZ"]["quality"]["holder"]["complete"] is True
    assert result["items"]["000001.SZ"]["quality"]["float_holder"]["complete"] is True


def test_collect_low_chip_sdk_failure_is_visible():
    mod = load_module()
    result = mod.collect_low_chip(FakeSDK({"stock_float_holders"}), ["000001.SZ"], sleep_seconds=0)
    assert result["holder_success"] == 1
    assert result["float_holder_success"] == 0
    assert result["errors"]["000001.SZ"]["float_holders"]["message"] == "FTShare request failed"


@pytest.fixture
def real_sdk(monkeypatch):
    """Load the installed SDK under an isolated name; all transport stays mocked."""
    import importlib
    import sys
    import types
    sdk_path = Path("/root/.cache/ftshare-sdk/lib/python3.11/site-packages/ftshare")
    if not sdk_path.is_dir():
        pytest.skip("installed FTShare SDK unavailable")
    package = types.ModuleType("_ftshare_regression")
    package.__path__ = [str(sdk_path)]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    return importlib.import_module(package.__name__ + ".exceptions")


@pytest.mark.parametrize("kind", ["http", "decode", "unknown"])
def test_public_errors_use_fixed_allowlist_without_truncated_secrets(monkeypatch, real_sdk, kind):
    mod = load_module()
    secret = "SENSITIVE_KEY_" + "z" * 80
    body = "upstream-private-body:" + "x" * 165 + secret
    failures = {
        "http": real_sdk.FtshareHTTPError(502, "https://example.invalid/" + secret, body),
        "decode": real_sdk.FtshareDecodeError("https://example.invalid/", body),
        "unknown": type("private_type_" + secret, (Exception,), {})(body),
    }
    assert mod.error_dict(failures[kind]) == {
        "code": "RuntimeError", "message": "FTShare request failed", "retryable": False,
    }
    calls, _ = install_rotating_sdk(monkeypatch, mod, {secret: failures[kind]})
    client = mod.RotatingFtshareClient(5, keys=[secret])
    with pytest.raises(RuntimeError, match="^FTShare request failed$"):
        client.stock_holders_number(stock_code="000001.SZ", raw=True)
    calls.clear()
    result = mod.collect_low_chip(client, ["000001.SZ"], sleep_seconds=0)
    public = result["errors"]["000001.SZ"]["holders"]
    assert public == {"code": "RuntimeError", "message": "FTShare request failed", "retryable": False}
    assert len(calls) == 2
    client.close()


@pytest.mark.parametrize("code,msg", [(403, "api_key_expired"), ("403", "api_key_invalid"), (401, "denied"), (429, "rate_limited")])
@pytest.mark.parametrize("exhaust", [False, True])
def test_real_sdk_structured_auth_rotation(monkeypatch, real_sdk, code, msg, exhaust):
    import importlib
    mod = load_module()
    response = importlib.import_module("_ftshare_regression.response")
    with pytest.raises(real_sdk.FtshareAPIError) as caught:
        response.raise_for_api_error({"code": code, "msg": msg})
    failure = caught.value
    if code == 403:
        assert msg not in str(failure)  # SDK drops msg from its rendered exception.
    good = FakeSDK().stock_holders_number(stock_code="000001.SZ", all_pages=True,
                                          page_size=200, max_pages=100, raw=True)
    calls, clients = install_rotating_sdk(monkeypatch, mod, {"a": failure, "b": failure if exhaust else good})
    client = mod.RotatingFtshareClient(5, keys=["a", "b"])
    kwargs = dict(stock_code="000001.SZ", all_pages=True, page_size=200, max_pages=100, raw=True)
    if exhaust:
        result = mod.collect_low_chip(client, ["000001.SZ", "000002.SZ"], sleep_seconds=0)
        assert result["stopped_reason"] == "credentials_exhausted"
        assert result["unattempted_symbols"] == ["000002.SZ"]
        with pytest.raises(mod.CredentialsExhausted):
            client.stock_holders_number(**kwargs)
        assert all(c.closed for c in clients)
    else:
        assert client.stock_holders_number(**kwargs) == good
    assert calls == [("a", kwargs), ("b", kwargs)]
    client.close()


@pytest.mark.parametrize("kind", ["ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout"])
def test_rotating_transport_errors_keep_retryability_without_body(monkeypatch, kind):
    mod = load_module()
    failure = getattr(mod.requests.exceptions, kind)("private body and truncated credential prefix")
    calls, _ = install_rotating_sdk(monkeypatch, mod, {"a": failure, "b": []})
    client = mod.RotatingFtshareClient(5, keys=["a", "b"])
    result = mod.collect_low_chip(client, ["000001.SZ"], sleep_seconds=0)
    assert result["errors"]["000001.SZ"]["holders"] == {
        "code": kind, "message": "FTShare transport temporarily unavailable", "retryable": True,
    }
    assert [key for key, _ in calls] == ["a", "a"]
    client.close()


@pytest.mark.parametrize("status", [401, 429])
def test_real_sdk_http_status_rotation(monkeypatch, real_sdk, status):
    mod = load_module()
    failure = real_sdk.FtshareHTTPError(status, "https://example.invalid/", "private response")
    # Classification must remain correct when the rendered message loses status.
    failure.args = ("opaque upstream error",)
    calls, clients = install_rotating_sdk(monkeypatch, mod, {"a": failure, "b": failure})
    client = mod.RotatingFtshareClient(5, keys=["a", "b"])
    result = mod.collect_low_chip(client, ["000001.SZ", "000002.SZ"], sleep_seconds=0)
    assert result["stopped_reason"] == "credentials_exhausted"
    assert [key for key, _ in calls] == ["a", "b"]
    assert all(c.closed for c in clients)


def test_collect_low_chip_marks_incomplete_holder_pagination():
    mod = load_module()

    class CappedSDK(FakeSDK):
        def stock_holders_number(self, **kwargs):
            return [{
                "code": 200,
                "data": {"pageNum": 1, "pageSize": 200, "total": 2, "pages": 2, "items": [{
                    "stock_code": kwargs["stock_code"],
                    "publish_date": "2026-04-17",
                    "report_date": "2025-12-31",
                    "holder_num": 100,
                }]},
            }]

    result = mod.collect_low_chip(CappedSDK(), ["000001.SZ"], sleep_seconds=0)
    assert result["items"]["000001.SZ"]["quality"]["holder"]["complete"] is False
    assert mod.count_low_chip_incomplete(result) == 1


def test_collect_market_uses_full_sdk_results():
    mod = load_module()
    result = mod.collect_market(FakeSDK(), "20260824", auction_page_size=200, enabled=True)
    assert result["summary"] == {
        "limit_up_returned": 64,
        "limit_up_break_returned": 16,
        "limit_down_returned": 27,
        "auction_returned": 5207,
    }
    assert all(result[key]["quality"]["complete"] for key in ("limit_up", "limit_up_break", "limit_down", "auction"))


def test_unwrap_sdk_rows_accepts_raw_envelope_and_row_list():
    mod = load_module()
    assert mod.unwrap_sdk_rows({"code": 200, "message": "success", "data": [{"id": 1}]}) == [{"id": 1}]
    assert mod.unwrap_sdk_rows([{"id": 2}]) == [{"id": 2}]
    with pytest.raises(RuntimeError, match="invalid row payload"):
        mod.unwrap_sdk_rows({"code": 200, "data": {"x": 1}})


def test_unwrap_paginated_sdk_pages_preserves_completeness_metadata():
    mod = load_module()
    pages = [
        {"code": 200, "data": {"pageNum": 1, "pageSize": 2, "total": 3, "pages": 2, "records": [{"id": 1}, {"id": 2}]}},
        {"code": 200, "data": {"pageNum": 2, "pageSize": 2, "total": 3, "pages": 2, "records": [{"id": 3}]}},
    ]
    rows, quality = mod.unwrap_paginated_sdk_pages(pages)
    assert [row["id"] for row in rows] == [1, 2, 3]
    assert quality["total"] == 3
    assert quality["pages"] == 2
    assert quality["fetched_pages"] == 2
    assert quality["complete"] is True


def test_unwrap_paginated_sdk_pages_flags_page_cap():
    mod = load_module()
    pages = [
        {"code": 200, "data": {"pageNum": 1, "pageSize": 2, "total": 5, "pages": 3, "records": [{"id": 1}, {"id": 2}]}},
        {"code": 200, "data": {"pageNum": 2, "pageSize": 2, "total": 5, "pages": 3, "records": [{"id": 3}, {"id": 4}]}},
    ]
    rows, quality = mod.unwrap_paginated_sdk_pages(pages)
    assert len(rows) == 4
    assert quality["page_cap_reached"] is True
    assert quality["complete"] is False


def test_compare_low_chip_reports_provider_deltas():
    mod = load_module()
    source = {"enrichments": {"000001.SZ": {"shareholder_metrics": {
        "shareholder_count": 110,
        "shareholder_change_pct": -2.0,
        "top10_float_ratio": 60.0,
        "report_period": "2025-12-31",
    }}}}
    collected = {"items": {"000001.SZ": {
        "holder_latest": {
            "holder_num": 100,
            "holder_num_change_ratio": "-3.5",
            "report_date": "2025-12-31",
        },
        "float_holder_latest": {"share_holding": "60.8"},
    }}}
    row = mod.compare_low_chip(source, collected)["items"]["000001.SZ"]
    assert row["holder_count_delta"] == -10
    assert row["holder_change_pct_delta"] == -1.5
    assert row["top10_float_ratio_delta"] == 0.8
    assert row["report_period_match"] is True


def test_atomic_write_json_preserves_payload(tmp_path):
    mod = load_module()
    output = tmp_path / "shadow.json"
    payload = {"status": "ok", "production_change_allowed": False}
    mod.atomic_write_json(output, payload)
    assert json.loads(output.read_text(encoding="utf-8")) == payload


def test_main_persists_degraded_snapshot_when_sdk_initialize_fails(tmp_path, monkeypatch):
    mod = load_module()
    source = tmp_path / "low-chip.json"
    output = tmp_path / "shadow.json"
    source.write_text(json.dumps({"data_as_of": "2026-08-24", "intersection": ["000001.SZ"], "enrichments": {}}), encoding="utf-8")

    def broken_client(*args, **kwargs):
        raise RuntimeError("sdk unavailable")

    # Keep the real calendar gate while providing a deterministic exchange verdict.
    calendar_gate = mod.shadow_calendar_gate
    monkeypatch.setattr(
        mod, "shadow_calendar_gate",
        lambda day: calendar_gate(day, lookup=lambda _: (True, "fixture")),
    )
    monkeypatch.setattr(mod, "create_sdk_client", broken_client)
    monkeypatch.setenv("LOW_CHIP_TRADE_DATE", "2026-08-24")
    monkeypatch.setattr("sys.argv", ["ftshare_shadow.py", "--input", str(source), "--output", str(output)])
    assert mod.main() == 2
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["status"] == "degraded"
    assert payload["errors"]["sdk_initialize"]["message"] == "FTShare request failed"
    assert payload["source"]["transport"] == "python-sdk"


def test_cli_and_output_are_sdk_shadow_only():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "public/data/ftshare-shadow.json" in text
    assert '"mode": "shadow_research_only"' in text
    assert '"production_change_allowed": False' in text
    assert '"transport": "python-sdk"' in text
    assert "FTShareMCPClient" not in text
    assert "parse_sse_json" not in text
    assert "--max-symbols" in text
    assert "--output" in text


def install_rotating_sdk(monkeypatch, mod, outcomes):
    import sys
    import types
    calls, clients = [], []

    class SDK:
        def __init__(self, **kwargs):
            self.key = (kwargs["headers"] or {}).get("FTSHARE_API_KEY")
            self.closed = False
            clients.append(self)

        def close(self):
            self.closed = True

        def stock_holders_number(self, **kwargs):
            calls.append((self.key, kwargs.copy()))
            value = outcomes[self.key]
            if isinstance(value, Exception):
                raise value
            return value

        stock_float_holders = stock_holders_number

    monkeypatch.setitem(sys.modules, "ftshare", types.ModuleType("ftshare"))
    monkeypatch.setitem(sys.modules, "ftshare.client", types.SimpleNamespace(FtshareClient=SDK))
    return calls, clients


@pytest.mark.parametrize("failure", [
    {"code": 429, "msg": "rate_limited"},
    [{"code": 200, "data": {"items": []}}, {"code": "429", "msg": "limited"}],
    RuntimeError("HTTP 429"),
    RuntimeError("HTTP 401 api_key_malformed"),
])
def test_rotation_retries_same_symbol_for_raw_and_raised_errors(monkeypatch, failure):
    mod = load_module()
    good = FakeSDK().stock_holders_number(stock_code="000001.SZ", all_pages=True,
                                          page_size=200, max_pages=100, raw=True)
    calls, clients = install_rotating_sdk(monkeypatch, mod, {"key-a": failure, "key-b": good})
    client = mod.RotatingFtshareClient(5, keys=["key-a", "key-b"])
    kwargs = dict(stock_code="000001.SZ", all_pages=True, page_size=200, max_pages=100, raw=True)
    try:
        assert client.stock_holders_number(**kwargs) == good
        assert calls == [("key-a", kwargs), ("key-b", kwargs)]
        assert clients[0].closed
    finally:
        client.close()
    assert clients[-1].closed


@pytest.mark.parametrize("stage", ["holders", "float_holders"])
def test_exhaustion_stops_pool_immediately(monkeypatch, stage):
    mod = load_module()
    calls = []

    class Limited(FakeSDK):
        def stock_holders_number(self, **kwargs):
            calls.append(("holders", kwargs["stock_code"]))
            if stage == "holders":
                return [{"code": 429, "msg": "rate_limited"}]
            return super().stock_holders_number(**kwargs)

        def stock_float_holders(self, **kwargs):
            calls.append(("float_holders", kwargs["stock_code"]))
            raise RuntimeError("HTTP 429 quota exhausted")

    monkeypatch.setattr(mod.time, "sleep", lambda _: pytest.fail("sleep after quota exhaustion"))
    result = mod.collect_low_chip(Limited(), ["000001.SZ", "000002.SZ", "000003.SZ"], sleep_seconds=0)
    expected = [("holders", "000001.SZ")]
    if stage == "float_holders":
        expected.append(("float_holders", "000001.SZ"))
    assert calls == expected
    assert result["stopped_reason"] == "credentials_exhausted"
    assert result["unattempted_symbols"] == ["000002.SZ", "000003.SZ"]
    assert result["errors"]["000001.SZ"][stage]["retryable"] is False


def test_exhausted_client_remains_terminal_and_redacts_all_keys(monkeypatch):
    mod = load_module()
    monkeypatch.setenv("FTSHARE_API_KEYS", "key-a,key-b")
    calls, _ = install_rotating_sdk(monkeypatch, mod, {
        "key-a": RuntimeError("HTTP 429 key-a"),
        "key-b": RuntimeError("HTTP 429 key-b key-a"),
    })
    client = mod.RotatingFtshareClient(5)
    for _ in range(2):
        with pytest.raises(RuntimeError) as caught:
            client.stock_holders_number(stock_code="000001.SZ", raw=True)
        message = str(caught.value)
        assert "key-a" not in message and "key-b" not in message
    assert len(calls) == 2
    client.close()
    assert "key-a" not in json.dumps(mod.error_dict(RuntimeError("key-a key-b")))


def test_numeric_symbols_in_errors_do_not_trigger_credential_exhaustion():
    mod = load_module()
    assert mod.is_rate_limited_error(RuntimeError("timeout fetching 604291.SH")) is False
    assert mod.is_credential_error(RuntimeError("timeout fetching 604011.SH")) is False


def test_keys_use_environment_deduplicate_and_file_fallback(monkeypatch, tmp_path):
    mod = load_module()
    credential = tmp_path / "keys.env"
    credential.write_text('FTSHARE_API_KEYS="file-a,file-b"\n')
    monkeypatch.setattr(mod, "FTSHARE_ENV_FILE", credential)
    monkeypatch.setenv("FTSHARE_API_KEYS", " env-a, env-b,env-a ")
    assert mod.ftshare_api_keys() == ["env-a", "env-b"]
    monkeypatch.delenv("FTSHARE_API_KEYS")
    assert mod.ftshare_api_keys() == ["file-a", "file-b"]


@pytest.mark.skipif(not Path("/root/.hermes/scripts/run_ftshare_shadow.py").is_file(), reason="host wrapper absent")
@pytest.mark.parametrize("producer_code,gate_code,expected", [(2, 0, 2), (0, 0, 0), (0, 1, 1), (1, 0, 1)])
def test_wrapper_preserves_failure_exit_and_scrubs_pythonpath(monkeypatch, producer_code, gate_code, expected):
    import runpy
    import subprocess
    import types
    calls = []
    monkeypatch.setenv("PYTHONPATH", "/incompatible-runtime")
    monkeypatch.setattr(Path, "exists", lambda _: True)

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return types.SimpleNamespace(stdout="", stderr="", returncode=producer_code if len(calls) == 1 else gate_code)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit) as caught:
        runpy.run_path("/root/.hermes/scripts/run_ftshare_shadow.py", run_name="__main__")
    assert caught.value.code == expected
    assert len(calls) == (1 if producer_code == 1 else 2)
    assert all("PYTHONPATH" not in kwargs.get("env", {"PYTHONPATH": "inherited"}) for _, kwargs in calls)


@pytest.mark.skipif(not Path("/root/.hermes/scripts/run_ftshare_shadow.py").is_file(), reason="host wrapper absent")
def test_wrapper_timeout_skips_stale_gate(monkeypatch, capsys):
    import runpy
    import subprocess
    monkeypatch.setattr(Path, "exists", lambda _: True)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        raise subprocess.TimeoutExpired(command, 2700, output="private partial output")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(SystemExit) as caught:
        runpy.run_path("/root/.hermes/scripts/run_ftshare_shadow.py", run_name="__main__")
    assert caught.value.code != 0
    assert len(calls) == 1
    assert "private partial output" not in capsys.readouterr().err


def test_main_exhaustion_writes_isolated_degraded_snapshot(tmp_path, monkeypatch):
    mod = load_module()
    source, output = tmp_path / "source.json", tmp_path / "shadow.json"
    source.write_text(json.dumps({"data_as_of": "2026-08-24", "intersection": ["000001.SZ", "000002.SZ"]}))
    original = source.read_bytes()
    calls = []

    class Limited(FakeSDK):
        def stock_holders_number(self, **kwargs):
            calls.append(kwargs["stock_code"])
            raise RuntimeError("HTTP 429")

        def stock_float_holders(self, **kwargs):
            pytest.fail("secondary endpoint called after exhaustion")

    monkeypatch.setattr(mod, "create_sdk_client", lambda _: Limited())
    monkeypatch.setattr(mod, "shadow_calendar_gate", lambda _: {"status": "run"})
    monkeypatch.setenv("LOW_CHIP_TRADE_DATE", "2026-08-24")
    monkeypatch.setattr("sys.argv", ["ftshare_shadow.py", "--input", str(source), "--output", str(output)])
    assert mod.main() == 2
    payload = json.loads(output.read_text())
    assert payload["status"] == "degraded"
    assert payload["production_effect"] == "none"
    assert payload["production_change_allowed"] is False
    assert payload["low_chip"]["unattempted_symbols"] == ["000002.SZ"]
    assert calls == ["000001.SZ"]
    assert source.read_bytes() == original


class NoPoolSDK(FakeSDK):
    def _forbidden(self, **kwargs):
        raise AssertionError("market pool route must not be called while disabled")

    limit_up_pool = limit_up_break_pool = limit_down_pool = auction_results = _forbidden


def test_collect_market_is_skipped_by_default_without_pool_calls():
    mod = load_module()
    result = mod.collect_market(NoPoolSDK(), "20260824")
    assert result["errors"] == {}
    assert result["summary"] == {}
    assert "limit_up" not in result
    assert result["skipped"] == {"reason": "market_pool_routes_unavailable", "routes": list(mod.MARKET_POOL_ROUTES)}


def test_main_low_chip_only_snapshot_is_ok_when_market_pools_disabled(tmp_path, monkeypatch):
    mod = load_module()
    source = tmp_path / "low-chip.json"
    output = tmp_path / "shadow.json"
    source.write_text(json.dumps({"data_as_of": "2026-08-24", "intersection": ["000001.SZ"], "enrichments": {}}),
                      encoding="utf-8")
    calendar_gate = mod.shadow_calendar_gate
    monkeypatch.setattr(
        mod, "shadow_calendar_gate",
        lambda day: calendar_gate(day, lookup=lambda _: (True, "fixture")),
    )
    monkeypatch.setattr(mod, "create_sdk_client", lambda *args, **kwargs: NoPoolSDK())
    monkeypatch.setenv("LOW_CHIP_TRADE_DATE", "2026-08-24")
    monkeypatch.setattr("sys.argv", ["ftshare_shadow.py", "--input", str(source), "--output", str(output),
                                     "--sleep-seconds", "0"])
    assert mod.main() == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["status"] == "ok"
    assert payload["market"]["skipped"]["reason"] == "market_pool_routes_unavailable"
