"""LH API collector tests (XML parsing, normalization, pagination, GW 이전)."""
from datetime import datetime

import pytest

from collectors import lh_api


SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<response>
  <header>
    <resultCode>00</resultCode>
    <resultMsg>NORMAL SERVICE.</resultMsg>
  </header>
  <body>
    <items>
      <item>
        <bidNum>L26-0001</bidNum>
        <bidDegree>0</bidDegree>
        <cstrtnJobGbNm>공사</cstrtnJobGbNm>
        <bidnmKor>경기도 화성시 ○○지구 조경공사</bidnmKor>
        <tndrCtrctMedCd>제한경쟁</tndrCtrctMedCd>
        <presmtPrc>1500000000</presmtPrc>
        <fdmtlAmt>1650000000</fdmtlAmt>
        <sunjungNm>적격심사</sunjungNm>
        <tndrdocAcptBgninDtm>20260420 10:00</tndrdocAcptBgninDtm>
        <tndrdocAcptEndDtm>20260505 14:00</tndrdocAcptEndDtm>
        <openDtm>20260506 11:00</openDtm>
        <zoneRstrct1>경기도</zoneRstrct1>
        <zoneRstrct2></zoneRstrct2>
        <bidProgrsStatus>공고중</bidProgrsStatus>
      </item>
      <item>
        <bidNum>L26-0002</bidNum>
        <bidnmKor>전국 건설폐기물처리</bidnmKor>
        <presmtPrc></presmtPrc>
        <tndrdocAcptBgninDtm>20260421 10:00</tndrdocAcptBgninDtm>
        <tndrdocAcptEndDtm>20260510 14:00</tndrdocAcptEndDtm>
      </item>
    </items>
    <numOfRows>10</numOfRows>
    <pageNo>1</pageNo>
    <totalCount>2</totalCount>
  </body>
</response>"""

NOW = datetime(2026, 12, 15, 10, 0)


def _client(xml_text):
    calls = []
    def _c(url, params, **kw):
        calls.append({"url": url, **params})
        return xml_text
    _c.calls = calls
    return _c


def test_default_url_is_gateway():
    assert lh_api.DEFAULT_BASE_URL == (
        "https://apis.data.go.kr/B552555/OpenBidInfoList/getOpenBidInfo")


def test_collect_skips_without_key():
    rows = lh_api.collect(service_key="", http_client=_client(SAMPLE_XML))
    assert rows == []


def test_collect_normalizes_xml():
    client = _client(SAMPLE_XML)
    rows = lh_api.collect(service_key="K", lookback_days=7, sleep_seconds=0,
                          now=NOW, http_client=client)
    assert len(rows) == 2
    by_no = {r["bid_no"]: r for r in rows}

    r0 = by_no["L26-0001"]
    assert r0["source"] == "lh_api"
    assert "조경공사" in r0["title"]
    assert r0["org_name"] == "한국토지주택공사"
    assert r0["region"] == "경기도"            # zoneRstrct → region (org_name prepend 폐기)
    assert r0["estimated_price"] == 1_500_000_000
    assert r0["base_price"] == 1_650_000_000   # 기초금액 → 추천 엔진 공고 실제값
    assert r0["decision_method"] == "적격심사"  # 낙찰자선정방법 → 추천 게이트
    assert r0["bid_type"] == "공사"
    assert r0["contract_method"] == "제한경쟁"
    assert r0["open_date"] == "2026-04-20 10:00"
    assert r0["close_date"] == "2026-05-05 14:00"
    assert r0["detail_url"].endswith("s_bidNum=L26-0001")

    r1 = by_no["L26-0002"]
    assert r1["estimated_price"] is None  # 빈 값
    assert r1["base_price"] is None
    assert r1["decision_method"] is None
    assert r1["bid_type"] == "기타"        # 업무구분이 비면 추천 대상 밖 (타스 6차)
    assert r1["region"] is None


def test_collect_paginates_when_total_exceeds_page_size():
    """totalCount=250, page_size=100, 7일 한 조각 → 3 pages 호출"""
    page1 = SAMPLE_XML.replace("<totalCount>2</totalCount>",
                               "<totalCount>250</totalCount>")
    client = _client(page1)
    lh_api.collect(service_key="K", page_size=100, lookback_days=7, sleep_seconds=0,
                   now=NOW, http_client=client)
    pages_called = [c.get("pageNo") for c in client.calls]
    assert pages_called == [1, 2, 3]


def test_collect_splits_window_into_7_day_chunks():
    """14일 조회 → 7일씩 두 조각, 겹치거나 빠지는 날 없음"""
    client = _client(SAMPLE_XML)
    lh_api.collect(service_key="K", lookback_days=14, sleep_seconds=0,
                   now=NOW, http_client=client)
    spans = [(c["tndrbidRegDtStart"], c["tndrbidRegDtEnd"]) for c in client.calls]
    assert spans == [("20261202", "20261208"), ("20261209", "20261215")]


def test_page_size_capped():
    client = _client(SAMPLE_XML)
    lh_api.collect(service_key="K", page_size=999, lookback_days=7, sleep_seconds=0,
                   now=NOW, http_client=client)
    assert client.calls[0]["numOfRows"] == lh_api.MAX_PAGE_SIZE


def test_collect_handles_empty_response():
    empty_xml = """<?xml version="1.0"?>
    <response><body><items></items><totalCount>0</totalCount></body></response>"""
    rows = lh_api.collect(service_key="K", sleep_seconds=0, now=NOW,
                          http_client=_client(empty_xml))
    assert rows == []


def test_collect_passes_date_range():
    captured = {}
    def fake(url, params, **kw):
        captured.update(params)
        return SAMPLE_XML
    lh_api.collect(service_key="K", lookback_days=7, sleep_seconds=0, now=NOW,
                   http_client=fake)
    assert "tndrbidRegDtStart" in captured
    assert "tndrbidRegDtEnd" in captured
    assert len(captured["tndrbidRegDtStart"]) == 8  # YYYYMMDD
    assert len(captured["tndrbidRegDtEnd"]) == 8


@pytest.mark.parametrize("xml_text", [
    # 게이트웨이 형식 오류
    """<?xml version="1.0"?><response><header><resultCode>30</resultCode>
    <resultMsg>SERVICE_KEY_IS_NOT_REGISTERED_ERROR</resultMsg></header></response>""",
    # 옛 공공데이터포털 형식 오류
    """<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>
    <returnAuthMsg>SERVICE_ACCESS_DENIED_ERROR</returnAuthMsg>
    <returnReasonCode>20</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>""",
    # 옛 주소가 돌려주던 안내 HTML
    """<!DOCTYPE html><html><head><title>안내</title></head><body>서비스 이전</body></html>""",
])
def test_error_responses_give_no_rows_and_no_exception(xml_text, caplog):
    rows = lh_api.collect(service_key="SECRETKEY", lookback_days=7, sleep_seconds=0,
                          now=NOW, http_client=_client(xml_text))
    assert rows == []
    assert "SECRETKEY" not in caplog.text


def test_parse_reports_error_code():
    _, _, err = lh_api._parse(
        "<response><header><resultCode>22</resultCode>"
        "<resultMsg>LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR</resultMsg>"
        "</header></response>")
    assert err and "22" in err


def test_keeps_highest_degree_per_bid_no():
    xml = """<response><header><resultCode>00</resultCode></header><body><items>
      <item><bidNum>L1</bidNum><bidDegree>1</bidDegree><bidnmKor>재공고</bidnmKor>
            <tndrdocAcptEndDtm>2026/12/20 10:00</tndrdocAcptEndDtm></item>
      <item><bidNum>L1</bidNum><bidDegree>0</bidDegree><bidnmKor>최초</bidnmKor>
            <tndrdocAcptEndDtm>2026/12/18 10:00</tndrdocAcptEndDtm></item>
    </items><totalCount>2</totalCount></body></response>"""
    rows = lh_api.collect(service_key="K", lookback_days=7, sleep_seconds=0,
                          now=NOW, http_client=_client(xml))
    assert len(rows) == 1
    assert rows[0]["title"] == "재공고"
    assert rows[0]["close_date"] == "2026-12-20 10:00"


@pytest.mark.parametrize("raw, want", [
    ("2026/05/04 10:00", "2026-05-04 10:00"),
    ("20260505 14:00", "2026-05-05 14:00"),
    ("202605051430", "2026-05-05 14:30"),
    ("20260505143000", "2026-05-05 14:30"),
    ("2026-05-05 14:30:00", "2026-05-05 14:30"),
    ("2026-5-5 9:00", "2026-05-05 09:00"),
    ("2026.05.05 14:30", "2026-05-05 14:30"),
    ("20260505", "2026-05-05"),
    ("", ""),
    (None, ""),
])
def test_normalize_date_variants(raw, want):
    assert lh_api._normalize_date(raw) == want


@pytest.mark.parametrize("job, want", [
    ("공사", "공사"), ("시설공사", "공사"), ("용역", "용역"), ("기술용역", "용역"),
    ("물품", "물품"), ("구매", "물품"), ("", "기타"), (None, "기타"), ("임대", "기타"),
])
def test_bid_type_mapping(job, want):
    assert lh_api._bid_type(job) == want


def test_http_errors_never_carry_service_key(monkeypatch):
    import requests

    def boom(url, params=None, **kw):
        raise requests.ConnectionError(
            f"HTTPSConnectionPool: Max retries exceeded with url: "
            f"/B552555/OpenBidInfoList/getOpenBidInfo?serviceKey={params['serviceKey']}&pageNo=1")

    monkeypatch.setattr(requests, "get", boom)
    with pytest.raises(RuntimeError) as ei:
        lh_api._http_get_xml(lh_api.DEFAULT_BASE_URL,
                             {"serviceKey": "abc%2Bdef==", "pageNo": 1}, sleep_seconds=0)
    assert "abc" not in str(ei.value)
    assert "serviceKey=***" in str(ei.value)


@pytest.mark.parametrize("code", ["00", "0", "000", "0000", "INFO-000"])
def test_zero_result_codes_are_success(code):
    xml = SAMPLE_XML.replace("<resultCode>00</resultCode>", f"<resultCode>{code}</resultCode>")
    items, total, err = lh_api._parse(xml)
    assert err is None and len(items) == 2 and total == 2


def test_rows_win_over_odd_result_code():
    xml = SAMPLE_XML.replace("<resultCode>00</resultCode>", "<resultCode>99</resultCode>")
    items, _, err = lh_api._parse(xml)
    assert err is None and len(items) == 2


def test_page_cap_per_window(caplog):
    """날짜 조건이 안 먹혀 전체가 내려와도 조각마다 쪽 상한까지만 부르고 경고를 남긴다"""
    page1 = SAMPLE_XML.replace("<totalCount>2</totalCount>",
                               "<totalCount>100000</totalCount>")
    client = _client(page1)
    with caplog.at_level("WARNING"):
        lh_api.collect(service_key="K", page_size=100, lookback_days=14, sleep_seconds=0,
                       now=NOW, http_client=client)
    assert len(client.calls) == 2 * lh_api.MAX_PAGES_PER_WINDOW
    assert max(c["pageNo"] for c in client.calls) == lh_api.MAX_PAGES_PER_WINDOW
    assert "까지만 받음" in caplog.text


def test_same_degree_keeps_later_close_date_regardless_of_order():
    xml = """<response><header><resultCode>00</resultCode></header><body><items>
      <item><bidNum>L2</bidNum><bidDegree>1</bidDegree><bidnmKor>늦은마감</bidnmKor>
            <tndrdocAcptEndDtm>2026/12/22 10:00</tndrdocAcptEndDtm></item>
      <item><bidNum>L2</bidNum><bidDegree>1</bidDegree><bidnmKor>이른마감</bidnmKor>
            <tndrdocAcptEndDtm>2026/12/19 10:00</tndrdocAcptEndDtm></item>
      <item><bidNum>L2</bidNum><bidDegree></bidDegree><bidnmKor>차수빈값</bidnmKor>
            <tndrdocAcptEndDtm>2026/12/30 10:00</tndrdocAcptEndDtm></item>
    </items><totalCount>3</totalCount></body></response>"""
    rows = lh_api.collect(service_key="K", lookback_days=7, sleep_seconds=0,
                          now=NOW, http_client=_client(xml))
    assert len(rows) == 1
    assert rows[0]["title"] == "늦은마감"
