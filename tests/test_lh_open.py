"""LH 개찰결과 읽기(collectors/lh_open.py, 2026-12-15) — 네트워크 없이.

화면 꼴은 2026-12-15 LH 전자조달 개찰결과 화면(목록 · 상세)에서 옮겼다. 업체 줄은 가짜 값이다
(업체 이름 · 사업자번호는 저장하지도 시험에 싣지도 않는다). 금액은 실제 공고 두 건의 개찰결과
(2604458 성남낙생 정보통신 2공구 · 2604459 안산장상 정보통신 2공구)에서 옮겼다.
"""
import pytest

from collectors import lh_open as O


# ── 공종 ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("title, trade", [
    ("성남낙생 A-2BL 아파트 정보통신공사 2공구", "통신"),
    ("남양주왕숙2 A-2BL 아파트 전기공사 2공구", "전기"),
    ("부산강동 A-1BL 아파트 소방시설공사 1공구", "소방"),
    ("(긴급)남양주진접2 A-7BL 아파트 옥외기계설비공사", "기계설비"),
    ("의왕청계2 A-1BL(신혼희망타운 480호) 아파트 조경공사", "조경"),
    ("남양주진접2 A-7BL 아파트 가스시설공사", "가스시설"),
    ("제주삼화 1단지 승강기 와이어로프 및 쉬브 교체", "승강기"),
    ("광명시흥 공공주택지구 석면 해체 및 제거 공사", "석면"),
    ("27년 인천권 노후 영구임대주택 냉방설비(에어컨) 설치공사", "냉난방"),
    ("아산읍내 체인지업 외관개선공사", "도장·외관"),
    ("인천영종1 단지 외부 재도장공사", "도장·외관"),
    ("부산명지 외국교육기관 건설공사", "기타"),
    (None, "기타"),
])
def test_trade_of(title, trade):
    assert O.trade_of(title) == trade


def test_trade_of_keeps_review_board_groups_first():
    """리뷰보드 갈래(TRADES)가 먼저 — 「전기 … 가스」 같은 공고명은 전기로 간다."""
    assert O.trade_of("도시기반 전기 및 가스공사") == "전기"


# ── 하한율 가리기 ─────────────────────────────────────────────────────────
def test_infer_lower():
    assert O.infer_lower(87.49, 87.498) == 87.495          # 2604458
    assert O.infer_lower(87.492, 87.501) == 87.495         # 2604459
    assert O.infer_lower(None, 87.9) == 87.495             # 하한율 미만 없음 · 1%p 안
    assert O.infer_lower(None, 90.9) is None               # 89.745 에서 1%p 넘게 위 — 못 가림
    assert O.infer_lower(88.0, 88.5) is None               # 사이에 알려진 값 없음
    assert O.infer_lower(87.0, None) is None
    # 후보가 둘 이상이면 못 가림(타스 10차) — 큰 값을 고르면 하한선이 높게 잡힌다
    assert O.infer_lower(86.807, 89.291) is None            # 88.745 · 87.495 (2604012)
    assert O.infer_lower(None, 87.687) is None              # 1%p 안에 87.495 · 86.745 (2601587)
    assert O.infer_lower(86.2, 86.3) == 86.245              # LH 공고문의 86.245%


# ── 목록 화면 ─────────────────────────────────────────────────────────────
_LIST = """
<div class="total">총 3 건</div>
<a href="javascript:fn_dds_open('2604458','00','Y','5','20','928','10','10');">성남낙생</a>
<td><a href="#" onclick="fn_dds_open('2604458','00','Y','5','20','928','10','10')">2604458</a></td>
<a href="javascript:fn_dds_open('2602811','01','','5','20','','10','50');">노후 국민임대</a>
<a href="javascript:fn_dds_open( '2603406' , '00' , 'Y' , '5' , '30' , '12' , '10' , '10' );">미사</a>
"""


def test_parse_list_dedupes_and_reads_codes():
    total, rows = O.parse_list(_LIST)
    assert total == 3
    assert [(r["bid_no"], r["bid_degree"]) for r in rows] == [
        ("2604458", "00"), ("2602811", "01"), ("2603406", "00")]
    r0 = rows[0]
    assert (r0["open_flag"], r0["med_code"], r0["count"], r0["job_code"], r0["sel_code"]) == (
        "Y", "20", 928, "10", "10")
    assert rows[1]["open_flag"] == "" and rows[1]["count"] == 0 and rows[1]["sel_code"] == "50"


def test_parse_list_empty():
    assert O.parse_list("") == (None, [])
    assert O.parse_list(None) == (None, [])


# ── 상세 화면 ─────────────────────────────────────────────────────────────
def _field(label, value):
    return f'<tr><th><label for="x">{label}</label></th><td> {value} </td></tr>'


def _detail(rows, head=None, price=True):
    head = head or ["순번", "사업자번호", "상호", "입찰금액", "예가대비 투찰률(%) A값 제외",
                    "선택번호", "제출일시", "비고"]
    top = [_field("입찰건명", "성남낙생 A-2BL 아파트 정보통신공사 2공구"),
           _field("개찰일시", "2026/12/15 14:00")]
    if price:
        top += [_field("기초금액", "8,343,731,000 원"), _field("예정가격", "8,327,629,000 원")]
    top += [_field("가격점수제외금액(A)", "562,594,486 원"),
            _field("낙찰제외기준금액", "7,557,035,595 원")]
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return ("<h2>개찰결과</h2><table>" + "".join(top) + "</table>"
            "<h3>목록정보</h3><table><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr>"
            + body + "</table>")


def _bid(i, amount, rate, note):
    return [str(i), "000-00-00000", "가업체", f"{amount:,}", f"{rate}", "1,5",
            "2026/12/15 10:00", note]


_ROWS = [
    _bid(1, 7_300_000_000, 86.9, "낙찰하한율미만"),
    _bid(2, 7_380_000_000, 87.498, "심사제외"),
    _bid(3, 7_391_759_395, 87.947, ""),
    _bid(4, 7_400_000_000, 88.0, "심사중"),
    _bid(5, 9_000_000_000, 99.0, "예가초과"),
]


def test_parse_detail_reads_amounts_and_first():
    d = O.parse_detail(_detail(list(reversed(_ROWS))))       # 순서와 무관 — 금액순으로 본다
    assert d["title"].startswith("성남낙생") and d["open_dt"] == "2026/12/15 14:00"
    assert (d["base_amount"], d["presmpt_amount"]) == (8_343_731_000, 8_327_629_000)
    assert (d["a_amount"], d["excl_base"]) == (562_594_486, 7_557_035_595)
    assert (d["bidder_count"], d["n_under"], d["n_excluded"]) == (5, 1, 1)
    assert d["max_under_rate"] == 86.9
    assert d["min_over_rate"] == 87.498                     # 심사제외도 하한율 위 — 하한율 가리기에 쓴다
    assert (d["first_amount"], d["first_rate"], d["first_note"]) == (7_391_759_395, 87.947, "")
    assert d["status"] == "ok" and d["note"] is None


def test_parse_detail_statuses():
    assert O.parse_detail(_detail([]))["status"] == "nobids"
    only_out = [_bid(1, 7_300_000_000, 86.9, "낙찰하한율미만"),
                _bid(2, 7_380_000_000, 87.498, "심사제외")]
    assert O.parse_detail(_detail(only_out))["status"] == "nofirst"
    assert O.parse_detail(_detail(_ROWS, price=False))["status"] == "noprice"


def test_parse_detail_rejects_other_pages():
    with pytest.raises(ValueError):
        O.parse_detail("<html>로그인이 필요합니다</html>")
    with pytest.raises(ValueError):
        O.parse_detail(_detail(_ROWS).replace("입찰금액", "금액"))      # 표 머리를 못 찾음
    with pytest.raises(ValueError):
        O.parse_detail(_detail(_ROWS).replace("투찰률", "비율"))        # 머리 모양이 다름


# ── 1순위 위치(실제 하한선 위 %p) ──────────────────────────────────────────────
NAKSAENG = {  # 2604458 — 예정가격 100억원 미만 · 277개사 심사제외 · 98% 선이 하한선
    "title": "성남낙생 A-2BL 아파트 정보통신공사 2공구", "sel_code": "10",
    "base_amount": 8_343_731_000, "presmpt_amount": 8_327_629_000,
    "a_amount": 562_594_486, "excl_base": 7_557_035_595, "n_excluded": 277,
    "max_under_rate": 87.49, "min_over_rate": 87.498, "first_amount": 7_391_759_395}
ANSAN = {  # 2604459 — 예정가격 101.18억 → 98% 기준 미적용 · 낙찰하한율선이 하한선
    "title": "안산장상 A-4BL 아파트 정보통신공사 2공구", "sel_code": "10",
    "base_amount": 10_063_298_000, "presmpt_amount": 10_118_356_000,
    "a_amount": 676_313_237, "excl_base": 9_116_826_872, "n_excluded": 0,
    "max_under_rate": 87.492, "min_over_rate": 87.501, "first_amount": 8_938_283_020}


def test_floor_amounts():
    low, f98 = O.floor_amounts(100.0, 100.0, 10.0, 87.495, 90.0)
    assert low == pytest.approx(10 + 90 * 0.87495)
    assert f98 == pytest.approx(0.98 * 90)
    assert O.floor_amounts(1.2e10, 1.2e10, 0, 87.495, 1.1e10)[1] is None   # 100억원 이상


def test_first_delta_98_line():
    d, kind = O.first_delta(NAKSAENG)
    assert kind == "98%" and 0.0015 < d < 0.0025              # 98% 선 위 0.002%p


def test_first_delta_lower_line_when_over_100eok():
    d, kind = O.first_delta(ANSAN)
    assert kind == "하한율" and 0.005 < d < 0.008             # 낙찰하한율선 위 0.0065%p


def test_first_delta_ignores_98_line_the_winner_did_not_clear():
    """1순위가 98% 선 아래면 그 공고엔 98% 기준이 없던 것 — 낙찰하한율선만 본다."""
    r = {**ANSAN, "presmpt_amount": 9_990_000_000, "first_amount": 8_830_000_000}
    d, kind = O.first_delta(r)
    assert kind == "하한율" and d is not None and d >= 0


def test_first_delta_without_lower_uses_98_line_when_excluded():
    r = {**NAKSAENG, "max_under_rate": None, "min_over_rate": 91.5}   # 하한율 못 가림
    d, kind = O.first_delta(r)
    assert kind == "98%" and 0.0015 < d < 0.0025
    assert O.first_delta({**r, "n_excluded": 0}) == (None, "하한율 못 가림")


def test_first_delta_rejects_missing_or_inconsistent():
    assert O.first_delta({**NAKSAENG, "first_amount": None}) == (None, "금액 없음")
    d, why = O.first_delta({**NAKSAENG, "first_amount": 7_000_000_000})   # 하한선 밑 1순위
    assert d is None and why.startswith("앞뒤 안 맞음")


def test_parse_detail_note_column_by_header_and_invalid_rows():
    """비고 칸은 머리글로 찾고, 무효 · 결격 줄은 1순위 · 하한율 추정에서 뺀다(타스 10차)."""
    head = ["순번", "사업자번호", "상호", "입찰금액", "예가대비 투찰률(%) A값 제외", "비고",
            "선택번호", "제출일시"]

    def row(i, amount, rate, note):
        return [str(i), "000-00-00000", "가업체", f"{amount:,}", f"{rate}", note, "1,5",
                "2026/12/15 10:00"]

    rows = [row(1, 7_300_000_000, 86.9, "낙찰하한율미만"),
            row(2, 7_385_000_000, 87.6, "무효"),            # 1순위보다 낮은 무효 투찰
            row(3, 7_391_759_395, 87.947, "적격")]
    d = O.parse_detail(_detail(rows, head=head))
    assert d["first_amount"] == 7_391_759_395 and d["first_note"] == "적격"
    assert d["min_over_rate"] == 87.947 and d["bidder_count"] == 2
    assert d["status"] == "ok" and d["note"] == "무효 · 결격 1줄 뺌"
