"""추천 엔진 — LH 공고 대상(2026-12-15) 회귀 시험. DB 없이 순수 함수만.

LH 는 공고마다 자체 기준으로 낙찰하한율을 정해(공고문 실측 84.995~89.745%) 나라장터
기록으로 짐작할 수 없다 — 공고 하한율이 있을 때만 추천한다.
LH 용역 · 물품은 나라장터 기록(기관유형 세그먼트)을 준용하고, LH 시설공사는 공고문 A금액 ·
낙찰제외기준금액으로 실제 하한선을 계산해 같은 공종 LH 개찰결과의 「1순위가 하한선 위 얼마」를
더한다(recommend_lh_construct — 지형님 「과거 동일 공종별 낙찰률을 참고해서 추천하길 바라」).
"""
import json
from decimal import Decimal

import pytest

from collectors import lh_notice, lh_open
from scripts import recommend_engine as re_


def _results(div="용역"):
    """공기업 적격심사 낙찰기록(합성) — 세그먼트가 서도록 충분히."""
    out = []
    for i in range(40):
        lw = 87.745
        out.append({
            "title": f"{div}{i}", "org_name": "한국농어촌공사", "bsns_div": div,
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


LH_BID = {  # LH 용역 — 나라장터 기록 준용 경로
    "source": "lh_api", "bid_no": "L26-0001", "title": "○○지구 소방시설 점검 용역",
    "org_name": "한국토지주택공사", "bid_type": "용역",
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
    book = re_.SegmentBook(_results("공사"))
    g2b = {**LH_BID, "source": "g2b_api_cnstwk", "bid_no": "R26BK0001-000", "bid_type": "공사",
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


# ── LH 시설공사 — 실제 하한선 + 같은 공종 1순위 위치 (2026-12-15) ─────────────────────
B, A, X = 8_000_000_000, 500_000_000, 7_360_000_000      # 98% 선 = 98 × X / B = 90.16%

LH_GONGSA = {
    "source": "lh_api", "bid_no": "2604999", "title": "○○ A-1BL 아파트 정보통신공사 1공구",
    "org_name": "한국토지주택공사", "bid_type": "공사", "decision_method": "적격심사",
    "estimated_price": 7_272_727_000, "base_price": B, "win_lower_rate": 87.495,
    "a_amount": A, "excl_base": X, "rule98_eok": 100,
}


def _hist(title, delta, sel="10", b=B, a=A, x=X, sj=99.9):
    """first_delta 가 delta(%p)를 돌려주는 개찰결과 한 줄 — 98% 선이 하한선인 꼴."""
    p = b * sj / 100
    f98 = 0.98 * x * p / b
    return {"title": title, "sel_code": sel, "base_amount": b, "presmpt_amount": p,
            "a_amount": a, "excl_base": x, "n_excluded": 50, "max_under_rate": 87.49,
            "min_over_rate": 87.6, "first_amount": f98 + delta * p / 100}


def _lh_book(extra=()):
    rows = [_hist("○○ 아파트 정보통신공사", d) for d in (0.001, 0.002, 0.003, 0.004, 0.005, 0.006)]
    rows += [_hist("○○ 아파트 조경공사", d) for d in (0.02, 0.04)]
    rows += [_hist("○○ 아파트 전기공사", 0.9, sel="50"), _hist("○○ 건설공사", 0.8, sel="50")]
    return re_.LhBook(rows + list(extra))


def _lh(rec):
    return json.loads(rec["rationale"])["lh"]


def test_lh_book_by_trade_and_skips_score_awards():
    book = _lh_book()
    assert book.skipped["종합심사형"] == 2                       # 선정방법 50 은 뺀다
    assert sorted(book.by_trade) == ["조경", "통신"]
    assert book.by_trade["통신"] == pytest.approx([0.001, 0.002, 0.003, 0.004, 0.005, 0.006])
    assert len(book.all) == 8 and len(book.sjs) == 10            # 사정률은 선정방법과 무관
    assert book.sajeong() is None                                 # 20건 미만 — 기본값
    ds, src, same = book.delta("통신")
    assert same and src == "LH 개찰결과 통신" and len(ds) == 6
    ds, src, same = book.delta("조경")                             # 2건 — 공사 전체로
    assert not same and len(ds) == 8 and src.startswith("LH 개찰결과 공사 전체")
    assert "통신 6건" in book.summary() and "종합심사형" in book.summary()


def test_lh_construct_uses_98_line_and_same_trade_gap():
    rec = re_.recommend(LH_GONGSA, re_.SegmentBook(_results("공사")), lh_book=_lh_book())
    lh = _lh(rec)
    assert lh["floor_98"] == pytest.approx(90.16)
    assert lh["floor"] == lh["floor_98"] > lh["floor_lower"]
    assert lh["trade"] == "통신" and lh["delta"] == pytest.approx(0.0035)
    assert lh["delta_n"] == 6 and lh["rule98"].startswith("적용")
    assert rec["rec_bid_rate"] == pytest.approx(90.1635)          # 하한선 + 통신 중앙값
    assert rec["est_lower_rate"] == 87.495
    assert rec["margin"] == pytest.approx(90.1635 - 87.495)
    assert rec["confidence"] == "medium" and rec["sample_count"] == 6
    assert rec["expected_sajeong"] == 100.0                       # LH 사정률 표본 부족
    assert rec["rec_bid_amount"] == 7_213_080_000                  # 80억 × 90.1635% (10원 올림)
    rat = json.loads(rec["rationale"])
    assert rat["segment"] == "LH 동일공종" and rat["basis"].startswith("LH — 공고문")
    assert lh["trade_first_rate_median"] is not None


def test_lh_construct_rationale_keeps_every_existing_key():
    """사이트가 읽는 근거 칸은 나라장터 추천과 같은 이름을 다 둔다."""
    g2b = re_.recommend({**LH_BID, "source": "g2b_api_cnstwk", "bid_type": "공사",
                         "win_lower_rate": 87.745}, re_.SegmentBook(_results("공사")))
    lh = re_.recommend(LH_GONGSA, re_.SegmentBook(_results("공사")), lh_book=_lh_book())
    assert set(json.loads(g2b["rationale"])) <= set(json.loads(lh["rationale"]))
    assert set(g2b) == set(lh)


def test_lh_construct_lower_line_when_it_is_higher():
    """A금액 비중이 크면 낙찰하한율선이 98% 선보다 높다 — 높은 쪽이 하한선."""
    bid = {**LH_GONGSA, "a_amount": 1_200_000_000, "excl_base": 7_000_000_000}
    lh = _lh(re_.recommend(bid, re_.SegmentBook(_results("공사")), lh_book=_lh_book()))
    assert lh["floor_lower"] > lh["floor_98"] and lh["floor"] == lh["floor_lower"]


def test_lh_construct_holds_without_a_amount_or_needed_excl_base():
    book, lb = re_.SegmentBook(_results("공사")), _lh_book()
    assert re_.recommend({**LH_GONGSA, "a_amount": None}, book, lh_book=lb) is None
    assert re_.recommend({**LH_GONGSA, "a_amount": 3_000_000_000}, book, lh_book=lb) is None
    assert re_.recommend({**LH_GONGSA, "excl_base": None}, book, lh_book=lb) is None
    assert re_.recommend({**LH_GONGSA, "excl_base": B * 2}, book, lh_book=lb) is None  # 잘못 읽은 값
    assert re_.recommend({**LH_GONGSA, "excl_base": B}, book, lh_book=lb) is None      # 기초금액을 집음
    assert re_.recommend({**LH_GONGSA, "base_price": None}, book, lh_book=lb) is None


def test_lh_construct_98_rule_by_price_range():
    book, lb = re_.SegmentBook(_results("공사")), _lh_book()
    # 예정가격이 100억원 이상으로만 나오는 공고 — 98% 기준 미적용 · 낙찰제외기준금액 없어도 추천
    big = {**LH_GONGSA, "base_price": 12_000_000_000, "excl_base": None}
    lh = _lh(re_.recommend(big, book, lh_book=lb))
    assert lh["rule98"].startswith("미적용") and lh["floor_98"] is None
    assert lh["floor"] == lh["floor_lower"]
    # 100억원 안팎(복수예비가격 범위가 걸침) — 적용으로 본다(보수)
    edge = {**LH_GONGSA, "base_price": 10_100_000_000, "excl_base": 9_300_000_000}
    lh = _lh(re_.recommend(edge, book, lh_book=lb))
    assert lh["rule98"].startswith("경계") and lh["floor_98"] == pytest.approx(98 * 9.3 / 10.1)
    # 98% 문구는 있는데 금액 상한을 못 읽음(0) — 적용
    lh = _lh(re_.recommend({**LH_GONGSA, "rule98_eok": 0}, book, lh_book=lb))
    assert lh["rule98"].startswith("적용(금액 상한 문구 못 읽음") and lh["floor_98"] is not None
    # 상한 문구 없이 낙찰제외기준금액만 읽음 — 100억원 미만 기준으로 본다
    lh = _lh(re_.recommend({**LH_GONGSA, "rule98_eok": None}, book, lh_book=lb))
    assert lh["rule98"] == "적용(예정가격 100억원 미만 · 낙찰제외기준금액만 읽음)"
    # 98% 문구도 낙찰제외기준금액도 못 읽음 — 98% 기준이 있는 것으로 보고 보류(타스 10차)
    assert re_.recommend({**LH_GONGSA, "rule98_eok": None, "excl_base": None},
                         book, lh_book=lb) is None
    # 같은 경우라도 예정가격이 100억원 이상으로만 나오면 98% 기준이 안 걸린다 — 낙찰하한율선으로
    lh = _lh(re_.recommend({**big, "rule98_eok": None}, book, lh_book=lb))
    assert lh["rule98"] == "미적용(예정가격 100억원 이상 · 98% 문구 못 읽음 — 있는 것으로 봄)"
    assert lh["floor"] == lh["floor_lower"]
    # 범위는 A금액을 빼지 않고 기초금액의 98~102% — A + (B − A) × 98% 로는 「미적용」이던 공고
    wide = {**LH_GONGSA, "base_price": 10_180_000_000, "a_amount": 2_000_000_000,
            "excl_base": 9_300_000_000}
    lh = _lh(re_.recommend(wide, book, lh_book=lb))
    assert lh["rule98"].startswith("경계") and lh["floor_98"] is not None


def test_lh_construct_falls_back_when_trade_is_thin():
    bid = {**LH_GONGSA, "title": "○○ 아파트 조경공사"}
    rec = re_.recommend(bid, re_.SegmentBook(_results("공사")), lh_book=_lh_book())
    assert rec["confidence"] == "low" and rec["sample_count"] == 8
    assert json.loads(rec["rationale"])["segment"] == "LH 공사 전체"


def test_lh_construct_without_history_stays_just_above_floor():
    rec = re_.recommend(LH_GONGSA, re_.SegmentBook(_results("공사")))      # 개찰결과 없음
    lh = _lh(rec)
    assert lh["delta"] == re_.LH_DEFAULT_DELTA and lh["delta_src"] == "LH 개찰결과 없음"
    assert rec["rec_bid_rate"] == pytest.approx(90.16 + re_.LH_DEFAULT_DELTA)
    assert rec["confidence"] == "low"


def test_lh_construct_never_below_floor_after_rounding():
    tiny = re_.LhBook([_hist("○○ 정보통신공사", 0.00001) for _ in range(6)])
    rec = re_.recommend(LH_GONGSA, re_.SegmentBook(_results("공사")), lh_book=tiny)
    assert _lh(rec)["delta"] == re_.LH_MIN_DELTA
    assert rec["rec_bid_rate"] > _lh(rec)["floor"]
    sj = rec["expected_sajeong"]                                   # 금액도 하한선 아래로 안 간다
    assert rec["rec_bid_amount"] >= B * sj / 100 * _lh(rec)["floor"] / 100


def test_lh_construct_uses_lh_sajeong_when_enough():
    rows = [_hist("○○ 정보통신공사", 0.002, sj=99.5 + i * 0.05) for i in range(21)]
    rec = re_.recommend(LH_GONGSA, re_.SegmentBook(_results("공사")), lh_book=re_.LhBook(rows))
    assert rec["expected_sajeong"] == pytest.approx(100.0)        # 99.5~100.5 의 중앙
    assert _lh(rec)["sajeong_src"] == "LH 개찰결과 21건 중앙값"


def test_lh_construct_decimal_inputs_from_db():
    bid = {**LH_GONGSA, "win_lower_rate": Decimal("87.4950"), "base_price": Decimal(B),
           "a_amount": A, "excl_base": X}
    rec = re_.recommend(bid, re_.SegmentBook(_results("공사")), lh_book=_lh_book())
    assert rec["rec_bid_rate"] == pytest.approx(90.1635)


def test_lh_service_still_uses_g2b_records():
    """LH 용역은 이번에 바꾸지 않았다 — 나라장터 기록 준용 그대로."""
    rec = re_.recommend({**LH_BID, "win_lower_rate": 88.745}, re_.SegmentBook(_results()),
                        lh_book=_lh_book())
    assert json.loads(rec["rationale"])["basis"].startswith("LH — 나라장터")


def test_load_active_bids_selects_cost_terms():
    cur = _Cur([])
    re_.load_active_bids(cur)
    sql = " ".join(cur.sql.split())
    assert "n.a_amount, n.excl_base, n.rule98_eok" in sql


def test_load_lh_history_query():
    cur = _Cur([{"title": "t", "sel_code": "10"}])
    assert re_.load_lh_history(cur) == [{"title": "t", "sel_code": "10"}]
    sql = " ".join(cur.sql.split())
    assert "FROM lh_open_results WHERE status = 'ok' AND job_code = %s" in sql
    assert "sel_code" in sql and cur.params == (lh_open.JOB_CONSTRUCT,)

