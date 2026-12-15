"""추천 엔진 — LH 공고 대상(2026-12-15) 회귀 시험. DB 없이 순수 함수만.

LH 는 공고마다 자체 기준으로 낙찰하한율을 정해(공고문 실측 84.995~89.745%) 나라장터
기록으로 짐작할 수 없다 — 공고 하한율이 있을 때만 추천한다.
"""
import json

from collectors import lh_notice
from scripts import recommend_engine as re_


def _results():
    """공기업 공사 적격심사 낙찰기록(합성) — 세그먼트가 서도록 충분히."""
    out = []
    for i in range(40):
        lw = 87.745
        out.append({
            "title": f"공사{i}", "org_name": "한국농어촌공사", "bsns_div": "공사",
            "base_price": 1_600_000_000 + i * 1_000_000, "presmpt_price": 1_450_000_000,
            "sajeong_rate": 100.0 + (i % 5 - 2) * 0.1, "win_lower_rate": lw,
            "win_bid_rate": lw + 0.20 + (i % 3) * 0.001, "bidder_count": 300,
        })
    rows = []
    for x in out:
        lw, wr = float(x["win_lower_rate"]), float(x["win_bid_rate"])
        rows.append({**x, "_lw": lw, "_m": wr - lw, "_sj": float(x["sajeong_rate"]),
                     "_otype": re_.org_type(x["org_name"]),
                     "_band": re_.amount_band(x["base_price"])})
    return rows


LH_BID = {
    "source": "lh_api", "bid_no": "L26-0001", "title": "○○지구 조경공사",
    "org_name": "한국토지주택공사", "bid_type": "공사",
    "estimated_price": 1_500_000_000, "base_price": 1_650_000_000,
    "win_lower_rate": None, "decision_method": "적격심사",
}


def test_source_sql_includes_lh_and_g2b():
    assert "lh_api" in re_.SOURCE_SQL and "g2b_api%%" in re_.SOURCE_SQL


def test_lh_without_announced_lower_is_held():
    """공고 하한율이 없는 LH 공고는 추천하지 않는다 — 과거 기록 최빈(87.745)이 있어도."""
    book = re_.SegmentBook(_results())
    assert re_.recommend(LH_BID, book) is None
    assert re_.recommend({**LH_BID, "win_lower_rate": 0}, book) is None


def test_lh_with_announced_lower_uses_it():
    book = re_.SegmentBook(_results())
    rec = re_.recommend({**LH_BID, "win_lower_rate": 88.745}, book)
    assert rec is not None and rec["source"] == "lh_api"
    assert rec["est_lower_rate"] == 88.745                  # 공고 하한율 그대로
    assert rec["rec_bid_rate"] >= 88.745                    # 하한 밑으로 내지 않는다
    assert rec["confidence"] in ("medium", "low")           # LH 는 '높음' 상한
    rat = json.loads(rec["rationale"])
    assert rat["lower_src"] == "공고"
    assert rat["base_src"] == "공고"                         # 기초금액 공고값 사용
    assert rat["basis"].startswith("LH")
    assert rec["rec_bid_amount"] > 0


def test_lh_non_qualification_methods_are_held():
    book = re_.SegmentBook(_results())
    lh = {**LH_BID, "win_lower_rate": 88.745}
    for dm in ("종합심사낙찰제", "협상에 의한 계약", "최저가"):
        assert re_.recommend({**lh, "decision_method": dm}, book) is None
    # 선정방법이 비고 공고 하한율도 없으면 보류 (종전 게이트 그대로)
    assert re_.recommend({**LH_BID, "decision_method": None}, book) is None


def test_g2b_bid_path_unchanged():
    """나라장터는 종전대로 — 공고 하한율이 있으면 그 값, 없으면 과거 기록 최빈."""
    book = re_.SegmentBook(_results())
    g2b = {**LH_BID, "source": "g2b_api_cnstwk", "bid_no": "R26BK0001-000",
           "org_name": "한국농어촌공사", "win_lower_rate": 87.745}
    rec = re_.recommend(g2b, book)
    assert rec["est_lower_rate"] == 87.745
    rat = json.loads(rec["rationale"])
    assert rat["lower_src"] == "공고" and rat["basis"] is None
    rec2 = re_.recommend({**g2b, "win_lower_rate": None}, book)
    assert rec2 is not None and rec2["est_lower_rate"] == 87.745
    assert json.loads(rec2["rationale"])["lower_src"] == "추정"


def test_lh_never_high_even_with_announced_lower():
    """공고 하한율 승격 뒤에 LH 제한을 둔다 — 발주기관 단계 + 공고 하한율이어도 LH 는
    '높음'이 아니다 (타스 6차). 같은 조건의 나라장터 공고는 '높음'."""
    rows = _results()
    lh_hist = [{**x, "org_name": "한국토지주택공사"} for x in rows[:10]]
    book = re_.SegmentBook(rows + lh_hist)
    lh = {**LH_BID, "win_lower_rate": 87.745}
    rec = re_.recommend(lh, book)
    assert json.loads(rec["rationale"])["segment"] == "발주기관"
    assert rec["confidence"] == "medium"
    g2b = {**lh, "source": "g2b_api_cnstwk"}
    assert re_.recommend(g2b, book)["confidence"] == "high"


class _Cur:
    def __init__(self, rows):
        self.rows, self.sql, self.params = rows, None, None

    def execute(self, sql, params=None):
        self.sql, self.params = sql, params

    def fetchall(self):
        return self.rows


def test_load_active_bids_takes_lh_lower_from_notice_cache():
    """LH 하한율은 공고문 캐시(lh_notice_lower, status='ok')에서 win_lower_rate 자리로 붙인다
    — 나라장터 공고값이 있으면 그것이 먼저."""
    cur = _Cur([{"source": "lh_api", "bid_no": "2604525", "win_lower_rate": None}])
    assert re_.load_active_bids(cur)[0]["bid_no"] == "2604525"
    sql = " ".join(cur.sql.split())
    assert "LEFT JOIN lh_notice_lower n" in sql
    assert "a.source = 'lh_api' AND n.bid_no = a.bid_no AND n.status = 'ok'" in sql
    assert "COALESCE(a.win_lower_rate, n.lower_rate) AS win_lower_rate" in sql
    assert "AND n.checked_at >= NOW() - (%s * INTERVAL '1 hour')" in sql   # 오래된 값은 안 씀
    assert cur.params[0] == lh_notice.FRESH_HOURS == 96
    assert re_.SOURCE_SQL.replace("source", "a.source") in sql
    assert " source " not in sql.replace("a.source", "")       # 모호한 열 이름 없음


def test_lh_lower_from_db_decimal_is_used():
    from decimal import Decimal
    book = re_.SegmentBook(_results())
    rec = re_.recommend({**LH_BID, "win_lower_rate": Decimal("88.7450")}, book)
    assert rec["est_lower_rate"] == 88.745 and rec["rec_bid_rate"] >= 88.745
