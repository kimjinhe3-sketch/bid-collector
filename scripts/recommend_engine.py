# -*- coding: utf-8 -*-
"""P1 추천 엔진 — 진행중 나라장터·LH 공고에 적정 투찰률·금액 산출 → bid_recommendations 캐시.

로직 (룰+통계, 설명가능):
  1. 낙찰하한율 추정: (공종, 금액대) 과거 최빈값 — 확신도(최빈 비중) 기록
  2. 예상 사정율:    세그먼트 계층 폴백 중앙값
  3. 마진:           세그먼트 마진 최빈 구간(0.005%p 빈) — 낙찰자 밀집 지점 조준
     (2026-08-26 적중권률 목표화로 p25에서 교체. 백테스트: 적중권 4.4→6.5%)
     + 저가 위험 게이트: 마진 산포(p90-최빈) > 1%p 면 추천 보류
       (저가 수주 = 낙찰돼도 원가 리스크. 백테스트: 발행분 저가율 21→11%)
     + 마진 다이얼(B안): 기관 이력상 약경쟁(참가 중앙 ≤6개사) 예측 시
       이력 낙찰마진 중앙의 절반으로 상향 — 저가 수주 방지 (상한 +3%p)
  4. 추천 투찰률 = 하한율 + 마진 (예정가격 대비 %)
     추천 투찰금액 = 기초금액추정(추정가격×공종별 배율) × 사정율 × 투찰률

세그먼트 계층 (표본 많은 쪽 우선, 2026-09-03 개편):
  발주기관×공종(n≥5) → 기관유형×공종×금액밴드(n≥8) → 기관유형×공종(n≥8)
  → 공종×하한율밴드(n≥5) → 공종 전체

confidence: high(기관 세그먼트 + 하한율 확신 ≥70%) / medium(유형·밴드 세그먼트) / low(그 외)
대상: 나라장터(g2b_api_*)·LH(lh_api) 진행중 공고, 공종 물품/공사/용역, 추정가격 존재.
  LH (2026-12-15): 공고에 낙찰하한율이 없어 하한율은 추정 폴백, 낙찰방식 게이트는
  낙찰자선정방법(sunjungNm), 기초금액은 공고값(fdmtlAmt). LH 개찰결과는 아직 안 모아
  학습·채점은 나라장터 기록(기관유형 세그먼트)을 준용한다.

Usage (DATABASE_URL 필요 — Actions):
    python -m scripts.recommend_engine
"""
from __future__ import annotations

import heapq
import json
import math
import os
import statistics
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from utils.logger import setup_logger, get_logger  # noqa: E402
from scripts.analyze_patterns import org_type, amount_band  # noqa: E402

EOK = 100_000_000

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS bid_recommendations (
    id               BIGSERIAL PRIMARY KEY,
    source           TEXT NOT NULL,
    bid_no           TEXT NOT NULL,
    rec_bid_rate     NUMERIC(8,4),     -- 추천 투찰률 (예정가격 대비 %)
    rec_bid_amount   BIGINT,           -- 추천 투찰금액 (원)
    est_lower_rate   NUMERIC(8,4),     -- 추정 낙찰하한율
    expected_sajeong NUMERIC(8,4),     -- 예상 사정율
    margin           NUMERIC(8,4),     -- 적용 마진 (p25)
    confidence       TEXT,             -- high / medium / low
    sample_count     INT,              -- 참조 세그먼트 표본수
    rationale        JSONB,            -- 근거 (세그먼트 경로·분포)
    computed_at      TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE(source, bid_no)
);
-- ③ 섀도우 모델 (기관 사정율 편향 반영) — 실제 노출 안 함, 채점 비교용 (2026-08-19)
ALTER TABLE bid_recommendations ADD COLUMN IF NOT EXISTS rec_bid_amount_v2 BIGINT;
ALTER TABLE bid_recommendations ADD COLUMN IF NOT EXISTS expected_sajeong_v2 NUMERIC(8,4);
-- 실행 순서 무관 보장: 공고 실제값 컬럼 (본생성은 수집기 init_db — 여기선 멱등 백업)
ALTER TABLE bid_announcements ADD COLUMN IF NOT EXISTS win_lower_rate NUMERIC(8,4);
ALTER TABLE bid_announcements ADD COLUMN IF NOT EXISTS base_price BIGINT;
ALTER TABLE bid_announcements ADD COLUMN IF NOT EXISTS prc_rng_bgn NUMERIC(6,2);
ALTER TABLE bid_announcements ADD COLUMN IF NOT EXISTS prc_rng_end NUMERIC(6,2);
ALTER TABLE bid_announcements ADD COLUMN IF NOT EXISTS decision_method TEXT;
-- 웹 정렬용: AI 추천 신뢰도 랭크 (high=3/medium=2/low=1, 추천 없음=NULL)
ALTER TABLE bid_announcements ADD COLUMN IF NOT EXISTS rec_rank SMALLINT;
"""


def _q(vals, p):
    vals = sorted(vals)
    if not vals:
        return None
    i = (len(vals) - 1) * p
    lo, hi = int(i), min(int(i) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (i - lo)


def _mode(vals, binw=0.005):
    """최빈 구간(binw 반올림) 중심값 — 낙찰자들이 가장 많이 서는 마진 지점.

    적중권률(오차 ±0.005%p) 목표 확정(2026-08-26)에 따라 p25 → 최빈 조준으로 교체.
    시간분리 백테스트 3,284건: 적중권 4.4→6.5% / 낙찰률 71.6→68.9% / 기대마진 -14%.
    """
    from collections import Counter as _C
    c = _C(round(v / binw) * binw for v in vals)
    return c.most_common(1)[0][0]


def _conn():
    import psycopg2
    from psycopg2.extras import RealDictCursor
    url = os.environ["DATABASE_URL"]
    if "sslmode=" not in url:
        url = f"{url}{'&' if '?' in url else '?'}sslmode=require"
    return psycopg2.connect(url, cursor_factory=RealDictCursor)


def load_results(cur) -> list[dict]:
    cur.execute(
        "SELECT title, org_name, bsns_div, base_price, presmpt_price, sajeong_rate,"
        "       win_lower_rate, win_bid_rate, bidder_count FROM bid_results "
        "WHERE decision_method LIKE '%적격%' AND win_lower_rate IS NOT NULL "
        "  AND win_bid_rate IS NOT NULL")
    out = []
    for x in cur.fetchall():
        lw, wr = float(x["win_lower_rate"]), float(x["win_bid_rate"])
        if not (0 <= wr - lw <= 15):
            continue
        sj = float(x["sajeong_rate"]) if x["sajeong_rate"] else None
        if sj is not None and not (95 <= sj <= 105):
            continue
        out.append({**x, "_lw": lw, "_m": wr - lw, "_sj": sj,
                    "_otype": org_type(x["org_name"]), "_band": amount_band(x["base_price"])})
    return out


class SegmentBook:
    """계층 폴백 룩업 — 사정율·마진·하한율·기초/추정 배율."""

    def __init__(self, results: list[dict]):
        self.by_org = defaultdict(list)
        self.by_otype = defaultdict(list)
        self.by_band = defaultdict(list)
        self.by_div = defaultdict(list)
        self.lower_by_div_band = defaultdict(list)
        self.ratio_by_div = defaultdict(list)
        self.sj_by_org = defaultdict(list)   # ③ 섀도우: 발주기관별 사정율
        self.by_otype_band = defaultdict(list)  # 중간층: 기관유형x공종x금액밴드 (2026-09-03)
        # 마진 다이얼용 경쟁 이력 — (참가업체수, 낙찰마진) (2026-08-25 B안)
        self.comp_by_ob = defaultdict(list)  # (기관, 공종, 금액밴드)
        self.comp_by_od = defaultdict(list)  # (기관, 공종)
        for x in results:
            div = x["bsns_div"]
            self.by_org[(x["org_name"], div)].append(x)
            self.by_otype[(x["_otype"], div)].append(x)
            self.by_otype_band[(x["_otype"], div, x["_band"])].append(x)
            self.by_band[(div, round(x["_lw"], 3))].append(x)
            self.by_div[div].append(x)
            self.lower_by_div_band[(div, x["_band"])].append(round(x["_lw"], 3))
            self.comp_by_ob[(x["org_name"], div, x["_band"])].append((x.get("bidder_count"), x["_m"]))
            self.comp_by_od[(x["org_name"], div)].append((x.get("bidder_count"), x["_m"]))
            if x["_sj"] is not None:
                self.sj_by_org[x["org_name"]].append(x["_sj"])
            if x["base_price"] and x["presmpt_price"]:
                r = x["base_price"] / x["presmpt_price"]
                if 0.9 <= r <= 1.3:
                    self.ratio_by_div[div].append(r)

    def est_lower(self, div: str, band: str) -> tuple[float | None, float, int]:
        vals = self.lower_by_div_band.get((div, band)) or []
        if not vals:
            vals = [round(x["_lw"], 3) for x in self.by_div.get(div, [])]
        if not vals:
            return None, 0.0, 0
        mode, cnt = Counter(vals).most_common(1)[0]
        return mode, cnt / len(vals), len(vals)

    def stats(self, org: str, otype: str, div: str, lower: float | None, band: str | None = None):
        # 사다리 개편(2026-09-03): 발주기관 n>=5 완화 + 유형x공종x밴드 중간층 신설.
        # 관심그룹 백테스트: 적중권 5.19→5.68% (관심 공고의 74%가 기관유형 광역
        # 세그로 떨어지던 것을 정밀층으로 흡수). n>=3 완화는 노이즈로 역효과.
        for level, items, min_n in (("발주기관", self.by_org.get((org, div)), 5),
                                    ("유형x밴드", self.by_otype_band.get((otype, div, band)), 8),
                                    ("기관유형", self.by_otype.get((otype, div)), 8)):
            if items and len(items) >= min_n:
                return level, items
        if lower is not None:
            items = self.by_band.get((div, round(lower, 3)))
            if items and len(items) >= 5:
                return "공종x하한율", items
        return "공종전체", self.by_div.get(div) or []

    def org_sajeong(self, org: str, seg_median: float, k: int = 8) -> float | None:
        """③ 기관 사정율 수축(shrinkage) 추정 — n<8 이면 None (섀도우 미적용).
        소표본 과적합 방지: (n*기관중앙 + k*세그중앙) / (n+k)."""
        vals = self.sj_by_org.get(org) or []
        if len(vals) < 8:
            return None
        org_med = statistics.median(vals)
        return (len(vals) * org_med + k * seg_median) / (len(vals) + k)

    def ratio(self, div: str) -> float:
        vals = self.ratio_by_div.get(div) or []
        return statistics.median(vals) if len(vals) >= 5 else 1.1  # 통상 부가세 배율

    def predict_weak_comp(self, org: str, div: str, band: str):
        """마진 다이얼(B안) 경쟁 예측 — 기관x공종x밴드(n>=2) 우선, 기관x공종(n>=3) 폴백.
        과거 참가업체수 중앙 <=6 이면 약경쟁 예측 → (이력 낙찰마진들, 참가수중앙, 표본수).
        백테스트(2026-08-25, 2512건): 정밀도 70%, 발동건 기대마진 0.55→1.21%p."""
        for hist, key, min_n in ((self.comp_by_ob, (org, div, band), 2),
                                 (self.comp_by_od, (org, div), 3)):
            past = hist.get(key) or []
            if len(past) >= min_n:
                bcs = [b for b, _ in past if b]
                if bcs and statistics.median(bcs) <= 6:
                    return [m for _, m in past], statistics.median(bcs), len(past)
                return None  # 이력 있고 경쟁 치열 → 폴백 안 내려감
        return None


BID_TYPE_MAP = {"물품": "물품", "공사": "공사", "용역": "용역"}

# 추천 대상 출처 — 나라장터 전체 + LH (2026-12-15). 대상·보류 정리·웹 정렬 랭크가 같은 조건을 쓴다.
SOURCE_SQL = "(source LIKE 'g2b_api%%' OR source = 'lh_api')"


STRATEGY_EPOCH = "2026-08-27"  # 최빈 조준 전환일 — 이전 채점은 구전략 성적이라 보정 근거에서 제외


def load_cell_corr(cur) -> dict[tuple[str, str], float]:
    """매트릭스 셀(공종×기관유형) 선별 보정 (2026-09-01, 사용자 설계).

    셀별 최근 성적(이동창 80건, n>=20)으로 분기:
      적중권률(|오차|<=0.005) >= 3% → 유지 (잘 맞는 셀은 건드리지 않음)
      이탈률(|오차|>0.1) > 60%     → 오차 중앙값만큼 보정 (클램프 -0.1 ~ +1.0%p)
    백테스트 3,481건: 관심 적중권 5.2→5.4% / 이탈 48.8→47.2% / 저가 동일.
    임계 완화(40~50%)는 과보정으로 적중권 훼손 — 60%가 검증된 값.
    """
    cur.execute(
        "SELECT div, org_type, diff FROM bid_rec_scores "
        "WHERE open_result_date >= %s AND div IS NOT NULL AND org_type IS NOT NULL "
        "ORDER BY open_result_date", (STRATEGY_EPOCH,))
    cells: dict[tuple[str, str], list[float]] = defaultdict(list)
    for r in cur.fetchall():
        cells[(r["div"], r["org_type"])].append(float(r["diff"]))
    out: dict[tuple[str, str], float] = {}
    strict: set[tuple[str, str]] = set()
    for key, errs in cells.items():
        errs = errs[-80:]
        if len(errs) < 20:
            continue
        hz = sum(1 for e in errs if abs(e) <= 0.005) / len(errs)
        outr = sum(1 for e in errs if abs(e) > 0.1) / len(errs)
        # 악성 셀 게이트 강화 (2026-09-14): 적중 안 되고 이탈만 쌓이는 셀은
        # 산포 임계를 절반(0.5)으로 — 예측 안 되는 구역 추천을 더 보수적으로.
        # 백테스트: 관심 이탈이하 46.8→46.4% / 저가 4.5→4.1% / 적중권 유지.
        if hz < 0.03 and outr > 0.55:
            strict.add(key)
        if hz < 0.03 and outr > 0.6:
            corr = max(-0.1, min(-statistics.median(errs), 1.0))
            if abs(corr) >= 0.01:
                out[key] = round(corr, 4)
    return out, strict


def load_seg_feedback(cur) -> dict[str, str]:
    """세그먼트 피드백 (score_recommendations 산출) — seg_key → flag."""
    try:
        cur.execute("SELECT seg_key, flag FROM bid_seg_feedback WHERE flag != 'ok'")
        return {r["seg_key"]: r["flag"] for r in cur.fetchall()}
    except Exception:
        return {}


# ── LH 하한율 추정 (2026-12-15) ──────────────────────────────────────────
# LH 공고(API)에는 낙찰하한율이 없다. 과거 낙찰기록 최빈값(book.est_lower)은
# 기관 유형·시기가 섞여 제도가 바뀐 뒤에도 옛 값을 낼 수 있어, LH 는 먼저
# "지금 진행 중인 나라장터 공기업 적격심사 공고에 실제로 걸린 하한율" 중 같은 공종·
# 추정가격이 가까운(1/3~3배) 이웃의 최빈값을 쓴다(하한율 구간은 추정가격으로 갈린다).
# 이웃이 모자라거나 최빈 비중이 낮으면 기존 최빈 추정으로 내려간다. 매 실행 자기 검증을 찍는다.
LH_LOWER_K = 9
LH_LOWER_MIN_SHARE = 0.6
# 이웃으로 인정하는 추정가격 차이 — 대상의 1/3~3배 안 (2026-12-15 타스 6차).
# 그 안에 k건이 없으면 이웃 추정을 하지 않는다 (소액 공고 하한율을 큰 공고에 빌리지 않게).
LH_LOWER_MAX_RATIO = 3.0
# 정상 하한율 범위(%) — 적격심사 하한율은 이 안에 든다. 단위가 다른 값(0.87745 등)을 거른다.
LH_LOWER_RANGE = (70.0, 100.0)
CUR_LOWER_OTYPE = "공기업·공단"


def load_current_lower(cur) -> dict[str, list[tuple[int, float, str]]]:
    """진행중 나라장터 공기업 적격심사 공고의 (추정가격, 공고 하한율, 금액밴드) — 공종별.
    대상 공고(load_active_bids)와 같은 날짜 조건 — 마감일이 오늘(KST) 이후인 것만.
    낙찰방법에 '적격'이 든 것 · 정상 하한율 범위만 (2026-12-15 타스 6차)."""
    today = (datetime.now(timezone.utc) + timedelta(hours=9)).date().isoformat()
    lo, hi = LH_LOWER_RANGE
    cur.execute(
        "SELECT org_name, bid_type, estimated_price, base_price, win_lower_rate "
        "FROM bid_announcements "
        "WHERE source LIKE 'g2b_api%%' AND win_lower_rate IS NOT NULL "
        "  AND win_lower_rate >= %s AND win_lower_rate < %s "
        "  AND decision_method LIKE '%%적격%%' "
        "  AND estimated_price > 0 AND bid_type = ANY(%s) "
        "  AND close_date IS NOT NULL AND SUBSTR(REPLACE(close_date,'/','-'),1,10) >= %s",
        (lo, hi, list(BID_TYPE_MAP), today))
    out: dict[str, list[tuple[int, float, str]]] = defaultdict(list)
    for r in cur.fetchall():
        if org_type(r["org_name"]) != CUR_LOWER_OTYPE:
            continue
        out[BID_TYPE_MAP[r["bid_type"]]].append(
            (int(r["estimated_price"]), float(r["win_lower_rate"]),
             amount_band(r["base_price"]) if r["base_price"] else ""))
    return out


def est_lower_current(pool: dict, div: str, presmpt: int | None,
                      k: int = LH_LOWER_K,
                      max_ratio: float = LH_LOWER_MAX_RATIO) -> tuple[float, float, int] | None:
    """추정가격이 가장 가까운 공기업 공고 k건의 하한율 최빈 → (하한율, 최빈 비중, k).
    이웃은 추정가격이 대상의 1/max_ratio~max_ratio배 안인 공고만 — 그 안에 k건이 없으면 None."""
    items = (pool or {}).get(div) or []
    if not presmpt or presmpt <= 0 or len(items) < k:
        return None
    lp = math.log(presmpt)
    lim = math.log(max_ratio) + 1e-12
    cand = [t for t in items if abs(math.log(t[0]) - lp) <= lim]
    if len(cand) < k:
        return None
    near = heapq.nsmallest(k, cand, key=lambda t: abs(math.log(t[0]) - lp))
    mode, cnt = Counter(round(t[1], 3) for t in near).most_common(1)[0]
    return mode, cnt / k, k


def validate_current_lower(pool: dict, book: "SegmentBook", k: int = LH_LOWER_K,
                           max_n: int = 400) -> dict[str, tuple[int, int, int, int]]:
    """자기 검증 — 공고 하한율이 있는 공기업 공고에서 한 건씩 빼고 추정해 맞힌 건수.
    공종 → (검증 건수, 이웃 추정 적중, 이웃 추정 발행[비중 기준 통과], 기존 최빈 추정 적중)."""
    out = {}
    for div, items in (pool or {}).items():
        if len(items) <= k:
            continue
        step = max(1, len(items) // max_n)
        n = hit = issued = hit_book = 0
        for i in range(0, len(items), step):
            p, lw, band = items[i]
            rest = items[:i] + items[i + 1:]
            est = est_lower_current({div: rest}, div, p, k)
            n += 1
            if est and est[1] >= LH_LOWER_MIN_SHARE:
                issued += 1
                hit += round(est[0], 3) == round(lw, 3)
            b = book.est_lower(div, band or amount_band(p * book.ratio(div)))[0]
            hit_book += b is not None and round(b, 3) == round(lw, 3)
        out[div] = (n, hit, issued, hit_book)
    return out


def load_active_bids(cur) -> list[dict]:
    today = (datetime.now(timezone.utc) + timedelta(hours=9)).date().isoformat()
    cur.execute(
        "SELECT source, bid_no, title, org_name, bid_type, estimated_price, "
        "       win_lower_rate, base_price, decision_method "
        "FROM bid_announcements "
        f"WHERE {SOURCE_SQL} AND estimated_price > 0 "
        "  AND bid_type = ANY(%s) "
        "  AND close_date IS NOT NULL AND SUBSTR(REPLACE(close_date,'/','-'),1,10) >= %s",
        (list(BID_TYPE_MAP), today))
    return [dict(r) for r in cur.fetchall()]


def recommend(bid: dict, book: SegmentBook, feedback: dict[str, str] | None = None,
              cell_corr: dict[tuple[str, str], float] | None = None,
              strict_cells: set[tuple[str, str]] | None = None,
              current_lower: dict | None = None) -> dict | None:
    div = BID_TYPE_MAP.get(bid["bid_type"])
    if not div:
        return None
    # 낙찰방식 게이트 — 우리 모델은 "하한선 위 최저가" 게임(적격심사제)에만 유효.
    # 협상·수의·최저가·규격가격동시 등은 게임 규칙이 달라 추천하지 않는다 (2026-08-21).
    dm = bid.get("decision_method")
    if dm:
        if "적격" not in dm:
            return None
    elif not bid.get("win_lower_rate"):
        # 방식 미상(구수집분)이면 공고 하한율 존재를 적격심사형 증거로 요구
        return None
    presmpt = bid["estimated_price"]
    ratio = book.ratio(div)
    # ② 기초금액: 공고 실제값 우선, 없으면 추정 폴백
    actual_base = bid.get("base_price")
    base_est = actual_base or (presmpt * ratio)
    band = amount_band(base_est)
    # ② 낙찰하한율: 공고 실제값 우선 (sucsfbidLwltRate), 없으면 최빈 추정 폴백
    actual_lower = bid.get("win_lower_rate")
    is_lh = bid.get("source") == "lh_api"
    lower_src = "공고" if actual_lower else "추정"
    if actual_lower:
        lower, lower_conf, lower_n = float(actual_lower), 1.0, 0
    else:
        cur_est = (est_lower_current(current_lower, div, presmpt)
                   if is_lh and current_lower else None)
        if cur_est and cur_est[1] >= LH_LOWER_MIN_SHARE:
            lower, lower_conf, lower_n = cur_est
            lower_src = "추정(현행 공기업 공고)"
        else:
            lower, lower_conf, lower_n = book.est_lower(div, band)
    if lower is None:
        return None
    otype = org_type(bid.get("org_name"))
    level, items = book.stats(bid.get("org_name") or "", otype, div, lower, band)
    if len(items) < 3:
        return None
    sjs = [x["_sj"] for x in items if x["_sj"] is not None]
    # 하한율 조건화 (2026-09-10): 낙찰자 마진 행태는 하한율 제도(87.745/84.245…)별로
    # 달라, 같은 하한율 건만으로 분포를 만들면 봉우리가 선명해지고 산포가 줄어
    # 게이트 통과율(커버리지)도 오른다. 백테스트: 관심 적중권 5.08→5.58%, 커버 68→81%.
    same_lw = [x for x in items if round(x["_lw"], 3) == round(lower, 3)]
    ms_src = same_lw if len(same_lw) >= 5 else items
    ms = [x["_m"] for x in ms_src]
    exp_sj = statistics.median(sjs) if sjs else 100.0

    # ── 저가 위험 게이트 (2026-08-26): 저가 수주 = 낙찰돼도 원가 리스크 ──
    # 세그먼트 낙찰 마진 산포(p90-최빈)가 넓으면 낙찰가 위치가 복불복이라
    # 어떤 값을 내도 저가/고가 도박 (산포>3 구간 실측 저가율 38.8%).
    # 이런 공고는 추천을 보류한다 — 백테스트: 저가율 21.4→11% 수준.
    spread = _q(ms, 0.90) - _mode(ms)
    # 악성 셀(적중 없고 이탈만 쌓임)은 임계 절반 — 예측 불가 구역 보수화 (2026-09-14)
    gate_th = 0.5 if (strict_cells and (div, otype) in strict_cells) else 1.0
    if spread > gate_th:
        return None

    # 적중권률 조준 — p25(안전빵)에서 최빈(낙찰자 밀집 지점)으로 (2026-08-26).
    # 정밀 빈 0.002 전 공종 확대 (2026-09-10, 하한율 조건화와 세트 — V3 백테스트).
    # 적응형 추정기 (2026-09-14): 공사 마진 분포는 뾰족한 봉우리(감리류)와
    # 매끈한 언덕(전기공사: 최빈 점유 2%, IQR 0.13%p)이 섞여 있다. 매끈한
    # 분포에 최빈은 고분산 추정 — 최빈 점유 <10% 인 공사는 중앙값 조준.
    # 백테스트: 전기공사 적중권 1.77→3.80%, 관심 이탈이하 46.5→42.6%.
    _mc = Counter(round(m / 0.002) * 0.002 for m in ms).most_common(1)[0]
    if div == "공사" and _mc[1] / len(ms) < 0.10:
        margin = statistics.median(ms)
        estimator = "중앙값(매끈한 분포)"
    else:
        margin = _mc[0]
        estimator = "최빈"

    # 매트릭스 셀 선별 보정 — 이탈률 높은 (공종×기관유형) 셀만 실전 오차만큼 조정
    ccorr = (cell_corr or {}).get((div, otype))
    if ccorr:
        margin = round(margin + ccorr, 4)

    # ── 마진 다이얼 (B안, 2026-08-25): 경쟁 약함 예측 시 저가 수주 방지 ──
    # 하한 근처(p25) 안전빵은 경쟁 치열 공고에선 정답이지만, 참가 1~3개사
    # 공고에선 낙찰자보다 3~4%p 낮게 써 수익을 버림(실측 남긴폭 중앙 3.8%p).
    # 발동 시 이력 낙찰마진 중앙의 절반 지점으로 상향 (상한 +3%p).
    dial = None
    weak = book.predict_weak_comp(bid.get("org_name") or "", div, band)
    if weak:
        hist_ms, med_bc, hist_n = weak
        margin_base = margin
        margin = round(min(max(margin, 0.5 * statistics.median(hist_ms)), margin + 3.0), 4)
        if margin > margin_base:
            dial = {"pred": "약경쟁", "med_bidders": med_bc, "hist_n": hist_n,
                    "margin_base": round(margin_base, 4)}
    rec_rate = round(lower + margin, 4)
    rec_amount = int(base_est * (exp_sj / 100) * (rec_rate / 100) // 10 * 10)

    # ③ 섀도우: 기관 사정율 편향(수축) 적용 금액 — 노출 안 함, 채점 비교 전용
    sj_v2 = book.org_sajeong(bid.get("org_name") or "", exp_sj)
    rec_amount_v2 = (int(base_est * (sj_v2 / 100) * (rec_rate / 100) // 10 * 10)
                     if sj_v2 is not None else None)

    # 신뢰도 — 하한율이 공고 실제값이면 한 단계 승격
    if level == "발주기관" and lower_conf >= 0.7:
        conf = "high"
    elif level in ("기관유형", "공종x하한율") and lower_conf >= 0.5:
        conf = "medium"
    else:
        conf = "low"
    if actual_lower and conf != "high":
        conf = "high" if level in ("발주기관", "기관유형") else "medium"
    # LH 는 LH 개찰결과로 채점되기 전까지 '높음'을 주지 않는다 — 공고 하한율 승격보다
    # 뒤에 둬야 나중에 LH 공고에 하한율이 생겨도 '높음'이 나가지 않는다 (2026-12-15 타스 6차)
    if is_lh and conf == "high":
        conf = "medium"

    # ── 세그먼트 피드백 반영 (실전 채점 기반 자동 보완 장치, 2026-08-21) ──
    # unreliable(|오차|중앙>3%p): 추천 보류
    # low_risk(저가율>30%, 2026-08-26)·under_risk·margin_low: 신뢰도 강등 + 근거 표기
    fb_flag = None
    if feedback:
        seg_key = f"{div}|{level}|{otype}"
        fb_flag = feedback.get(seg_key)
        if fb_flag == "unreliable":
            return None
        if fb_flag in ("low_risk", "under_risk", "margin_low"):
            conf = {"high": "medium", "medium": "low", "low": "low"}[conf]
    return {
        "source": bid["source"], "bid_no": bid["bid_no"],
        "rec_bid_rate": rec_rate, "rec_bid_amount": rec_amount,
        "rec_bid_amount_v2": rec_amount_v2,
        "expected_sajeong_v2": round(sj_v2, 4) if sj_v2 is not None else None,
        "est_lower_rate": lower, "expected_sajeong": round(exp_sj, 4),
        "margin": round(margin, 4), "confidence": conf, "sample_count": len(items),
        "rationale": json.dumps({
            "segment": level, "n": len(items),
            "lower_src": lower_src,
            "basis": "LH — 나라장터 낙찰기록 준용(LH 개찰결과 미수집)" if is_lh else None,
            "base_src": "공고" if actual_base else "추정",
            "lower_mode_share": round(lower_conf, 3), "lower_n": lower_n,
            "seg_feedback": fb_flag, "dial": dial, "spread": round(spread, 3),
            "cell_corr": ccorr, "estimator": estimator,
            "base_ratio": round(ratio, 4), "band": band, "org_type": otype,
            "margin_p25_p50_p75": [round(_q(ms, p), 3) for p in (0.25, 0.5, 0.75)],
            "sajeong_iqr": [round(_q(sjs, p), 3) for p in (0.25, 0.75)] if len(sjs) >= 4 else None,
        }, ensure_ascii=False),
    }


def main() -> int:
    setup_logger(level="INFO")
    logger = get_logger("recommend_engine")
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
            results = load_results(cur)
            if len(results) < 50:
                logger.warning("학습 표본 부족(%d) — 추천 생략", len(results))
                return 0
            book = SegmentBook(results)
            bids = load_active_bids(cur)
            feedback = load_seg_feedback(cur)
            if feedback:
                print(f"[recommend_engine] 세그먼트 피드백 반영: {len(feedback)}건 {feedback}")
            cell_corr, strict_cells = load_cell_corr(cur)
            if cell_corr:
                print(f"[recommend_engine] 매트릭스 셀 보정: "
                      + ", ".join(f"{d}·{o} {c:+.2f}%p" for (d, o), c in sorted(cell_corr.items())))
            if strict_cells:
                print(f"[recommend_engine] 악성 셀 게이트 강화(임계 0.5): "
                      + ", ".join(f"{d}·{o}" for d, o in sorted(strict_cells)))
            logger.info("학습 %d건 / 대상 공고 %d건", len(results), len(bids))

            lh_bids = [b for b in bids if b["source"] == "lh_api"]
            current_lower = load_current_lower(cur) if lh_bids else None
            if lh_bids:
                print(f"[recommend_engine] LH 대상 {len(lh_bids)}건 · 선정방법 "
                      f"{dict(Counter(b.get('decision_method') or '(빈값)' for b in lh_bids).most_common(6))}")
                print(f"[recommend_engine] 현행 공기업 공고 하한율 풀: "
                      + ", ".join(f"{d} {len(v)}건" for d, v in sorted(current_lower.items())))
                for d, (n, hit, issued, hit_book) in sorted(
                        validate_current_lower(current_lower, book).items()):
                    print(f"[recommend_engine] 하한율 자기검증 {d}: {n}건 중 "
                          f"이웃추정 발행 {issued}·적중 {hit} ({hit / issued * 100 if issued else 0:.1f}%)"
                          f" | 기존 최빈추정 적중 {hit_book} ({hit_book / n * 100 if n else 0:.1f}%)")

            recs = [r for r in (recommend(b, book, feedback, cell_corr, strict_cells, current_lower)
                                for b in bids) if r]
            if lh_bids:
                lh_recs = [r for r in recs if r["source"] == "lh_api"]
                print(f"[recommend_engine] LH 추천 {len(lh_recs)}건 / 대상 {len(lh_bids)}건 "
                      f"(신뢰도 {dict(Counter(r['confidence'] for r in lh_recs))})")
            cols = ("source", "bid_no", "rec_bid_rate", "rec_bid_amount",
                    "rec_bid_amount_v2", "expected_sajeong_v2", "est_lower_rate",
                    "expected_sajeong", "margin", "confidence", "sample_count", "rationale")
            import psycopg2.extras
            sql = (f"INSERT INTO bid_recommendations ({', '.join(cols)}) "
                   f"VALUES ({', '.join('%(' + c + ')s' for c in cols)}) "
                   f"ON CONFLICT (source, bid_no) DO UPDATE SET "
                   + ", ".join(f"{c}=EXCLUDED.{c}" for c in cols if c not in ("source", "bid_no"))
                   + ", computed_at=NOW()")
            psycopg2.extras.execute_batch(cur, sql, recs, page_size=200)
            # 재평가에서 게이트(방식·저가위험·피드백)로 보류된 진행중 공고의
            # 기존 추천은 삭제 — 웹에 낡은 추천이 남는 것 방지 (2026-08-26).
            # 마감된 공고의 추천은 채점(join) 재료라 건드리지 않는다.
            rec_nos = {r["bid_no"] for r in recs}
            stale = [b["bid_no"] for b in bids if b["bid_no"] not in rec_nos]
            if stale:
                cur.execute("DELETE FROM bid_recommendations WHERE bid_no = ANY(%s)", (stale,))
                cur.execute(
                    "UPDATE bid_announcements SET rec_rank = NULL "
                    f"WHERE bid_no = ANY(%s) AND {SOURCE_SQL}", (stale,))
                print(f"[recommend_engine] 게이트 보류 정리: 기존 추천 {cur.rowcount}건 회수")
            # 웹 "AI 추천" 정렬용 랭크를 공고 테이블에 동기화
            cur.execute(
                "UPDATE bid_announcements a SET rec_rank = sub.rank "
                "FROM (SELECT bid_no, CASE confidence WHEN 'high' THEN 3 "
                "      WHEN 'medium' THEN 2 ELSE 1 END AS rank "
                "      FROM bid_recommendations) sub "
                f"WHERE a.bid_no = sub.bid_no AND {SOURCE_SQL.replace('source', 'a.source')}")
        conn.commit()
        by_conf = Counter(r["confidence"] for r in recs)
        n_dial = sum(1 for r in recs if '"pred": "약경쟁"' in r["rationale"])
        print(f"[recommend_engine] 추천 {len(recs)}건 저장 (high {by_conf.get('high',0)} / "
              f"medium {by_conf.get('medium',0)} / low {by_conf.get('low',0)}) "
              f"| 마진 다이얼 발동 {n_dial}건")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
