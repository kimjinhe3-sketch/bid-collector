import json
from pathlib import Path

from collectors import g2b_api


FIXTURE = Path(__file__).parent / "fixtures" / "g2b_sample.json"


def _load_fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _mock_client(sample: dict):
    calls = []

    def _client(url, params, **kwargs):
        calls.append((url, dict(params)))
        return sample

    _client.calls = calls
    return _client


def test_fetch_operation_parses_and_normalizes():
    sample = _load_fixture()
    client = _mock_client(sample)

    rows = g2b_api.fetch_operation(
        service_key="TEST_KEY",
        operation="getBidPblancListInfoServc",
        bid_type="용역",
        source="g2b_api_servc",
        inqry_bgn="202604220000",
        inqry_end="202604222359",
        page_size=100,
        sleep_seconds=0,
        http_client=client,
    )

    assert len(rows) == 12
    first = rows[0]
    assert first["source"] == "g2b_api_servc"
    assert first["bid_type"] == "용역"
    assert first["bid_no"] == "20260422001-00"
    assert first["title"] == "AI 기반 데이터 분석 플랫폼 구축 용역"
    assert first["org_name"] == "한국정보화진흥원"
    assert first["estimated_price"] == 850_000_000
    assert first["open_date"] == "2026-04-22 10:00"
    assert first["close_date"] == "2026-05-06 10:00"
    assert first["detail_url"].startswith("https://")


def test_fetch_operation_single_page_no_extra_calls():
    sample = _load_fixture()
    client = _mock_client(sample)

    g2b_api.fetch_operation(
        service_key="TEST_KEY",
        operation="getBidPblancListInfoServc",
        bid_type="용역",
        source="g2b_api_servc",
        inqry_bgn="202604220000",
        inqry_end="202604222359",
        page_size=100,
        sleep_seconds=0,
        http_client=client,
    )
    assert len(client.calls) == 1
    _, params = client.calls[0]
    assert params["pageNo"] == 1
    assert params["numOfRows"] == 100
    assert params["serviceKey"] == "TEST_KEY"
    assert params["type"] == "json"
    assert params["inqryDiv"] == 1


def test_fetch_operation_paginates_when_total_exceeds_page_size():
    sample = _load_fixture()

    call_counter = {"n": 0}

    def client(url, params, **kwargs):
        call_counter["n"] += 1
        data = json.loads(FIXTURE.read_text(encoding="utf-8"))
        data["response"]["body"]["totalCount"] = 25
        data["response"]["body"]["pageNo"] = params["pageNo"]
        return data

    rows = g2b_api.fetch_operation(
        service_key="TEST_KEY",
        operation="getBidPblancListInfoThng",
        bid_type="물품",
        source="g2b_api_thng",
        inqry_bgn="202604220000",
        inqry_end="202604222359",
        page_size=10,
        sleep_seconds=0,
        http_client=client,
    )

    assert call_counter["n"] == 3
    assert len(rows) == 12 * 3


def test_collect_all_iterates_all_operations():
    sample = _load_fixture()
    client = _mock_client(sample)

    rows = g2b_api.collect_all(
        service_key="TEST_KEY",
        page_size=100,
        sleep_seconds=0,
        lookback_days=1,
        http_client=client,
    )

    # 5 operations: 물품 / 용역 / 공사 / 외자 / 기타
    assert len(client.calls) == 5
    sources = {r["source"] for r in rows}
    assert sources == {"g2b_api_thng", "g2b_api_servc", "g2b_api_cnstwk",
                       "g2b_api_frgcpt", "g2b_api_etc"}
    assert len(rows) == 12 * 5


def test_fetch_operation_tolerates_exceptions():
    def broken_client(url, params, **kwargs):
        raise RuntimeError("network down")

    rows = g2b_api.fetch_operation(
        service_key="TEST_KEY",
        operation="getBidPblancListInfoServc",
        bid_type="용역",
        source="g2b_api_servc",
        inqry_bgn="202604220000",
        inqry_end="202604222359",
        page_size=100,
        sleep_seconds=0,
        http_client=broken_client,
    )
    assert rows == []


def test_safe_int_handles_garbage():
    assert g2b_api._safe_int(None) is None
    assert g2b_api._safe_int("") is None
    assert g2b_api._safe_int("abc") is None
    assert g2b_api._safe_int("123") == 123
    assert g2b_api._safe_int("123.45") == 123
    assert g2b_api._safe_int(789) == 789


def test_yesterday_range_format():
    from datetime import datetime
    start, end = g2b_api._yesterday_range(now=datetime(2026, 4, 23, 10, 30))
    assert start == "202604220000"
    assert end == "202604222359"


def test_split_range_keeps_seven_days_or_less():
    from collectors.base import split_range
    assert split_range("202612010000", "202612142359", 7) == [
        ("202612010000", "202612072359"), ("202612080000", "202612142359")]
    assert split_range("202612080000", "202612142359", 7) == [("202612080000", "202612142359")]
    assert split_range("202612140000", "202612142359", 7) == [("202612140000", "202612142359")]


def test_collect_all_splits_lookback_over_seven_days():
    """조달청 조회기간 상한 7일(2026-11-10~) — 14일 구간은 7일씩 두 번 묻는다."""
    from datetime import datetime
    empty = {"response": {"header": {"resultCode": "00"}, "body": {"items": [], "totalCount": 0}}}
    client = _mock_client(empty)
    g2b_api.collect_all(service_key="TEST_KEY", page_size=100, sleep_seconds=0,
                        lookback_days=14, now=datetime(2026, 12, 15, 11, 0), http_client=client)
    ranges = {(p["inqryBgnDt"], p["inqryEndDt"]) for _, p in client.calls}
    assert ranges == {("202612010000", "202612072359"), ("202612080000", "202612142359")}
    assert len(client.calls) == (5 + 3) * 2   # 목록 5종 + 기초금액 3종, 두 구간씩


def test_warns_when_response_has_no_list(monkeypatch):
    seen = []

    class _L:
        def warning(self, msg, *a): seen.append(msg % a)
        def info(self, *a, **k): pass
        def exception(self, *a, **k): pass

    monkeypatch.setattr(g2b_api, "logger", _L())
    err = {"nkoneps.com.response.ResponseError": {"header": {"resultCode": "07", "resultMsg": "입력범위값 초과 에러"}}}
    rows = g2b_api.fetch_operation(service_key="K", operation="getBidPblancListInfoServc", bid_type="용역",
                                   source="g2b_api_servc", inqry_bgn="202612010000", inqry_end="202612142359",
                                   page_size=100, sleep_seconds=0, http_client=_mock_client(err))
    assert rows == []
    assert any("목록 없는 응답" in s for s in seen)


def test_split_range_rejects_nonpositive_days():
    import pytest
    from collectors.base import split_range
    with pytest.raises(ValueError):
        split_range("202612010000", "202612142359", 0)


def test_null_body_does_not_crash_and_warns(monkeypatch):
    seen = []

    class _L:
        def warning(self, msg, *a): seen.append(msg % a)
        def info(self, *a, **k): pass
        def exception(self, *a, **k): seen.append("EXC")

    monkeypatch.setattr(g2b_api, "logger", _L())
    nullbody = {"response": {"header": {"resultCode": "00"}, "body": None}}
    rows = g2b_api.fetch_operation(service_key="K", operation="getBidPblancListInfoThng", bid_type="물품",
                                   source="g2b_api_thng", inqry_bgn="202612080000", inqry_end="202612142359",
                                   page_size=100, sleep_seconds=0, http_client=_mock_client(nullbody))
    assert rows == []
    assert any("목록 없는 응답" in s for s in seen) and "EXC" not in seen


def test_later_page_without_list_is_skipped_not_fatal(monkeypatch):
    sample = _load_fixture()
    pages = {"n": 0}
    err = {"nkoneps.com.response.ResponseError": {"header": {"resultCode": "22"}}}

    def client(url, params, **kw):
        pages["n"] += 1
        if params["pageNo"] == 2:
            return err
        out = json.loads(json.dumps(sample))
        out["response"]["body"]["totalCount"] = 3 * len(_extract(sample))
        return out

    def _extract(s):
        return g2b_api._extract_items(s["response"]["body"])

    n_per = len(_extract(sample))
    rows = g2b_api.fetch_operation(service_key="K", operation="getBidPblancListInfoServc", bid_type="용역",
                                   source="g2b_api_servc", inqry_bgn="202612080000", inqry_end="202612142359",
                                   page_size=n_per, sleep_seconds=0, http_client=client)
    assert pages["n"] == 3            # 1쪽 · 2쪽(목록 없음 — 건너뜀) · 3쪽
    assert len(rows) == 2 * n_per     # 1쪽과 3쪽만
