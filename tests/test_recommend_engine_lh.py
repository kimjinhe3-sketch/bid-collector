"""추천 엔진 — LH 공고 대상 추가(2026-12-15) 회귀 시험. DB 없이 순수 함수만."""
import json
from datetime import datetime, timedelta, timezone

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


def _pool():
    # 추정가격이 15억 근처인 공기업 공고는 89.745, 멀리 있는 것은 다른 값.
    # 가격대마다 12건 — 한 건을 빼고 재는 자기 검증에서도 3배 안 이웃이 9건 넘게 남게.
    near = [(1_400_000_000 + i * 20_000_000, 89.745, "10~30억") for i in range(12)]
    far = [(30_000_000_000 + i * 1_000_000_000, 85.495, "30~100억") for i in range(12)]
    return {"공사": near + far}


LH_BID = {
    "source": "lh_api", "bid_no": "L26-0001", "title": "○○지구 조경공사",
    "org_name": "한국토지주택공사", "bid_type": "공사",
    "estimated_price": 1_500_000_000, "base_price": 1_650_000_000,
    "win_lower_rate": None, "decision_method": "적격심사",
}


def test_source_sql_includes_lh_and_g2b():
    assert "lh_api" in re_.SOURCE_SQL and "g2b_api%%" in re_.SOURCE_SQL


def test_est_lower_current_uses_nearest_estimated_price():
    est = re_.est_lower_current(_pool(), "공사", 1_500_000_000)
    assert est == (89.745, 1.0, re_.LH_LOWER_K)
    assert re_.est_lower_current(_pool(), "공사", 40_000_000_000)[0] == 85.495
    assert re_.est_lower_current({}, "공사", 1_500_000_000) is None
    assert re_.est_lower_current(_pool(), "공사", None) is None


def test_lh_bid_gets_recommendation_with_current_lower():
    book = re_.SegmentBook(_results())
    rec = re_.recommend(LH_BID, book, current_lower=_pool())
    assert rec is not None
    assert rec["source"] == "lh_api"
    assert rec["est_lower_rate"] == 89.745
    assert rec["confidence"] in ("medium", "low")      # LH 는 '높음' 상한
    rat = json.loads(rec["rationale"])
    assert rat["lower_src"] == "추정(현행 공기업 공고)"
    assert rat["base_src"] == "공고"                     # 기초금액 공고값 사용
    assert rat["basis"].startswith("LH")
    assert rec["rec_bid_amount"] > 0


def test_lh_bid_falls_back_to_book_without_pool():
    book = re_.SegmentBook(_results())
    rec = re_.recommend(LH_BID, book, current_lower=None)
    assert rec is not None
    assert rec["est_lower_rate"] == 87.745                  # 과거 기록 최빈
    assert json.loads(rec["rationale"])["lower_src"] == "추정"


def test_lh_non_qualification_methods_are_held():
    book = re_.SegmentBook(_results())
    for dm in ("종합심사낙찰제", "협상에 의한 계약", "최저가"):
        assert re_.recommend({**LH_BID, "decision_method": dm}, book,
                             current_lower=_pool()) is None
    # 선정방법이 비고 공고 하한율도 없으면 보류 (종전 게이트 그대로)
    assert re_.recommend({**LH_BID, "decision_method": None}, book,
                         current_lower=_pool()) is None


def test_g2b_bid_path_unchanged():
    book = re_.SegmentBook(_results())
    g2b = {**LH_BID, "source": "g2b_api_cnstwk", "bid_no": "R26BK0001-000",
           "org_name": "한국농어촌공사", "win_lower_rate": 87.745}
    rec = re_.recommend(g2b, book, current_lower=_pool())
    assert rec["est_lower_rate"] == 87.745                  # 공고 하한율 그대로
    rat = json.loads(rec["rationale"])
    assert rat["lower_src"] == "공고" and rat["basis"] is None
    # 같은 공고를 current_lower 없이 돌려도 결과가 같다 (나라장터 경로 무변경)
    rec2 = re_.recommend(g2b, book)
    assert rec2 == rec


def test_validate_current_lower_counts():
    book = re_.SegmentBook(_results())
    v = re_.validate_current_lower(_pool(), book)
    n, hit, issued, hit_book = v["공사"]
    assert n == 24 and issued == 24 and hit == 24
    assert 0 <= hit_book <= n


def test_est_lower_current_ignores_far_neighbors():
    """추정가격이 3배 넘게 차이 나는 공고는 이웃으로 인정하지 않는다 (타스 6차)"""
    small = {"물품": [(50_000_000 + i * 1_000_000, 87.995, "5억 미만") for i in range(30)]}
    assert re_.est_lower_current(small, "물품", 3_000_000_000) is None
    # 50억 대상: 15억대(3배 초과)와 300억대(6배)뿐이면 추정하지 않는다
    assert re_.est_lower_current(_pool(), "공사", 5_000_000_000) is None
    # 40억 대상: 15억대 12건이 모두 3배 안이라 추정한다
    assert re_.est_lower_current(_pool(), "공사", 4_000_000_000) == (89.745, 1.0, re_.LH_LOWER_K)


class _Cur:
    def __init__(self, rows):
        self.rows, self.sql, self.params = rows, None, None

    def execute(self, sql, params=None):
        self.sql, self.params = sql, params

    def fetchall(self):
        return self.rows


def test_load_current_lower_uses_active_qualification_bids_only():
    rows = [
        {"org_name": "한국농어촌공사", "bid_type": "공사", "estimated_price": 1_500_000_000,
         "base_price": 1_650_000_000, "win_lower_rate": 89.745},
        {"org_name": "서울특별시", "bid_type": "공사", "estimated_price": 1_500_000_000,
         "base_price": None, "win_lower_rate": 87.745},          # 공기업 아님 — 빠짐
    ]
    cur = _Cur(rows)
    pool = re_.load_current_lower(cur)
    assert pool == {"공사": [(1_500_000_000, 89.745, re_.amount_band(1_650_000_000))]}
    assert "close_date" in cur.sql and "%%적격%%" in cur.sql
    assert "win_lower_rate >= %s AND win_lower_rate < %s" in cur.sql
    lo, hi, types, today = cur.params
    assert (lo, hi) == re_.LH_LOWER_RANGE
    assert today == (datetime.now(timezone.utc) + timedelta(hours=9)).date().isoformat()


def test_lh_never_high_even_with_announced_lower():
    """공고 하한율 승격 뒤에 LH 제한을 둔다 — 발주기관 단계 + 공고 하한율이어도 LH 는
    '높음'이 아니다 (타스 6차). 같은 조건의 나라장터 공고는 '높음'."""
    rows = _results()
    lh_hist = [{**x, "org_name": "한국토지주택공사"} for x in rows[:10]]
    book = re_.SegmentBook(rows + lh_hist)
    lh = {**LH_BID, "win_lower_rate": 87.745}
    rec = re_.recommend(lh, book, current_lower=_pool())
    assert json.loads(rec["rationale"])["segment"] == "발주기관"
    assert rec["confidence"] == "medium"
    g2b = {**lh, "source": "g2b_api_cnstwk"}
    assert re_.recommend(g2b, book)["confidence"] == "high"
