"""LH 전자조달 개찰결과 읽기 (2026-12-15).

LH 시설공사는 1순위가 「실제 하한선」 바로 위에 붙는다 — 실제 하한선은
  ① 낙찰하한율선: A금액 + (예정가격 − A금액) × 낙찰하한율
  ② 98% 선(예정가격 100억원 미만일 때): 낙찰제외기준금액 × (예정가격 ÷ 기초금액) × 98%
중 높은 쪽이다. 2026-12-15 실측: 성남낙생 정보통신(예정가격 83억, 928개사)은 하한율과
98% 선 사이 277개사가 「심사제외」되고 1순위가 98% 선 +0.002%p, 안산장상 정보통신
(예정가격 101억 — 98% 선 미적용, 796개사)은 1순위가 하한율선 +0.007%p.
추천 엔진은 같은 공종(소방 · 통신 · 전기 …)의 과거 1순위가 실제 하한선 위 얼마에
붙었는지를 여기서 모은 표(lh_open_results)로 잰다.

경로 (LH 전자조달 ebid.lh.or.kr, 로그인 없음):
  1) 목록  TenderOpenListCmd.dev  (개찰일 범위 · 업무구분 · targetRow 로 10건씩)
  2) 상세  TenderOpenDetailCmd.dev 에 POST (bidNum · bidDegree)
     → 기초금액 · 예정가격 · A금액 · 낙찰제외기준금액 + 업체별 입찰금액 · 투찰률(A값 제외) · 비고
업체 이름 · 사업자번호는 읽지 않는다(필요 없다).

네트워크가 필요한 것은 fetch_* 뿐이고 나머지는 순수 함수(시험 대상)다.
"""
from __future__ import annotations

import html as _html
import re
import time
from typing import Callable

BASE = "https://ebid.lh.or.kr/"
LIST_PATH = "ebid.et.tp.cmd.TenderOpenListCmd.dev"
DETAIL_PATH = "ebid.et.tp.cmd.TenderOpenDetailCmd.dev"
HEADERS = {"User-Agent": "Mozilla/5.0"}
PAGE_ROWS = 10           # 목록 한 쪽의 줄 수 (targetRow 1 · 11 · 21 …)
JOB_CONSTRUCT = "10"     # 업무구분: 시설공사
PARSER_VERSION = 1
# 비고 값 — 1순위 후보에서 빼는 것
NOTE_UNDER = "낙찰하한율미만"
NOTE_EXCLUDED = "심사제외"      # 98% 선 미만 등으로 심사 대상에서 빠짐
NOTE_OVER = "예가초과"
NOT_CANDIDATE = (NOTE_UNDER, NOTE_EXCLUDED, NOTE_OVER)
# 투찰 자체가 무효인 줄 — 1순위 후보에도, 하한율 추정에도 넣지 않는다(타스 10차 · 넉 달 치 1순위
# 비고에는 없었다: 적격 130 · 심사중 45 · 미심사 25 · 포기 8 · 점수미달 1). 「점수미달 · 부적격」은
# 적격심사 결과라 가격은 유효한 투찰 — 그대로 둔다.
INVALID_MARKS = ("무효", "결격")

DDL = """
CREATE TABLE IF NOT EXISTS lh_open_results (
    bid_no          TEXT NOT NULL,
    bid_degree      TEXT NOT NULL,
    job_code        TEXT,
    med_code        TEXT,
    sel_code        TEXT,
    title           TEXT,
    open_dt         TEXT,
    base_amount     BIGINT,
    presmpt_amount  BIGINT,
    a_amount        BIGINT,
    excl_base       BIGINT,
    bidder_count    INTEGER,
    n_under         INTEGER,
    n_excluded      INTEGER,
    max_under_rate  NUMERIC(8,4),
    min_over_rate   NUMERIC(8,4),
    first_rate      NUMERIC(8,4),
    first_amount    BIGINT,
    first_note      TEXT,
    status          TEXT NOT NULL,
    note            TEXT,
    parser_ver      INTEGER,
    fetched_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (bid_no, bid_degree)
);
"""

# 리뷰보드 「공종(업종)별 낙찰 분포」(score_recommendations)와 같은 갈래 · 같은 순서
TRADES = ("전기", "정보통신", "통신", "소방", "기계설비", "건축",
          "토목", "조경", "숲가꾸기", "산림", "포장")
_TRADE_ALIAS = {"정보통신": "통신", "숲가꾸기": "산림"}


# LH 공사에 많은 갈래 — 위 TRADES 에 안 걸린 공고명만 본다(위 갈래는 리뷰보드와 같게 둔다).
# 2026-12-15 넉 달 치(8/15~12/15) 「기타」 89건 중 가스시설 22 · 승강기 교체 · 보일러 · 석면 해체 ·
# 재도장이 섞여 있어 갈랐다(지형님 「과거 동일 공종별 낙찰률을 참고해서 추천하길 바라」).
_LH_EXTRA = (("가스", "가스시설"), ("승강기", "승강기"), ("석면", "석면"),
             ("냉난방", "냉난방"), ("냉방", "냉난방"), ("보일러", "냉난방"),
             ("도장", "도장·외관"), ("외관", "도장·외관"))


def trade_of(title: str | None) -> str:
    """공고명 → 공종(소방 · 통신 · 전기 · 가스시설 … · 없으면 '기타')."""
    t = title or ""
    for k in TRADES:
        if k in t:
            return _TRADE_ALIAS.get(k, k)
    for k, name in _LH_EXTRA:
        if k in t:
            return name
    return "기타"


# 낙찰자선정방법 코드 50 — 넉 달 치 35건이 모두 예정가격 100억원 이상이고 하한율 미달 ·
# 심사제외가 0건, 1순위가 82~84%대로 하한선과 무관했다(2026-12-15). 종합심사형으로 보고(추정)
# 「1순위가 하한선 위 얼마」 기록에서 뺀다 — 추천 엔진은 적격심사 공고만 추천한다.
SEL_NOT_FLOOR = ("50",)


# LH 적격심사 낙찰하한율로 쓰이는 값(2026-12 공고문 · 개찰결과 실측 + 조달청 표).
# 86.245 는 LH 공고문 2604522 · 2604523 「낙찰하한율(예정가격 대비 86.245%)」(2026-12-15 타스 10차
# 「빠진 값 점검」). 87.745 는 LH 공고문 29건 · 개찰결과 넉 달 치 어디에도 필요한 자리가 없어 넣지
# 않는다 — 넣으면 아래 「후보가 하나일 때만」 규칙에서 없는 후보 때문에 표본을 잃는다.
KNOWN_LOWERS = (89.745, 88.745, 87.495, 86.745, 86.245, 85.495, 84.995, 84.245,
                82.995, 82.495, 81.995, 79.995, 77.995, 74.995)


def infer_lower(max_under: float | None, min_over: float | None,
                max_gap: float = 1.0) -> float | None:
    """하한율 미만 최고 투찰률 · 그 밖 최저 투찰률(A값 제외) → 그 사이의 알려진 하한율.
    하한율 미만이 하나도 없으면 최저 투찰률 아래 max_gap 안을 본다. 그 구간에 알려진 값이
    정확히 하나일 때만 쓰고, 없거나 둘 이상이면 못 가림(None) — 큰 값을 골라 쓰면 하한선이
    높게 잡혀 「하한선 위 폭」이 작아진다(2026-12-15 타스 10차 · 넉 달 치 174건 중 4건)."""
    if min_over is None:
        return None
    if max_under is None:
        cands = [c for c in KNOWN_LOWERS if min_over - max_gap - 1e-9 <= c <= min_over + 1e-9]
    else:
        cands = [c for c in KNOWN_LOWERS if max_under + 1e-9 < c <= min_over + 1e-9]
    return cands[0] if len(cands) == 1 else None


# ── 목록 ────────────────────────────────────────────────────────────────
_ROW_RE = re.compile(
    r"fn_dds_open\(\s*'(\d+)'\s*,\s*'(\d+)'\s*,\s*'([^']*)'\s*,\s*'(\d*)'\s*,\s*'(\d*)'\s*,"
    r"\s*'(\d*)'\s*,\s*'(\d*)'\s*,\s*'(\d*)'\s*\)")
_TOTAL_RE = re.compile(r"총\s*([\d,]+)\s*건")


def parse_list(html: str) -> tuple[int | None, list[dict]]:
    """목록 화면 → (총 건수, 줄들). 줄: 공고번호 · 차수 · 개찰공개 · 진행상태 · 계약방법 코드 ·
    참가 수 · 업무구분 · 선정방법 코드. 같은 공고가 한 쪽에 두 번 나오므로 겹친 것은 뺀다."""
    m = _TOTAL_RE.search(html or "")
    total = int(m.group(1).replace(",", "")) if m else None
    seen, rows = set(), []
    for g in _ROW_RE.findall(html or ""):
        key = (g[0], g[1])
        if key in seen:
            continue
        seen.add(key)
        rows.append({"bid_no": g[0], "bid_degree": g[1], "open_flag": g[2], "status_code": g[3],
                     "med_code": g[4], "count": int(g[5]) if g[5].isdigit() else 0,
                     "job_code": g[6], "sel_code": g[7]})
    return total, rows


# ── 상세 ────────────────────────────────────────────────────────────────
def _clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", _html.unescape(s)).strip()


def _num(s: str | None) -> float | None:
    if s is None:
        return None
    v = s.replace(",", "").replace("원", "").replace("%", "").strip()
    try:
        return float(v)
    except ValueError:
        return None


def _field(html: str, label: str) -> str | None:
    """「<th><label>예정가격</label></th><td> 8,327,629,000 원</td>」 꼴의 값."""
    pat = (r">\s*" + re.escape(label) + r"\s*(?:</label>\s*)?</th>\s*<td[^>]*>(.*?)</td>")
    m = re.search(pat, html or "", flags=re.S)
    return _clean(m.group(1)) if m else None


_TR_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S)
_TD_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.S)


def parse_detail(html: str) -> dict:
    """개찰결과 상세 → 요약 한 줄. 표 모양이 예상과 다르면 ValueError (부르는 쪽이 error 로 적는다)."""
    if "개찰결과" not in (html or "") or "목록정보" not in html:
        raise ValueError(f"개찰결과 상세 화면이 아님 (응답 {len(html or '')}자)")
    out = {
        "title": _field(html, "입찰건명"),
        "open_dt": _field(html, "개찰일시"),
        "base_amount": _num(_field(html, "기초금액")),
        "presmpt_amount": _num(_field(html, "예정가격")),
        "a_amount": _num(_field(html, "가격점수제외금액(A)")),
        "excl_base": _num(_field(html, "낙찰제외기준금액")),
    }
    j = html.find("목록정보")
    header, rows = None, []
    for tr in _TR_RE.findall(html[j:]):
        cells = [_clean(c) for c in _TD_RE.findall(tr)]
        if not cells:
            continue
        if header is None and any("입찰금액" in c for c in cells):
            header = cells
            continue
        if header and cells[0].isdigit() and len(cells) >= len(header):
            rows.append(cells)
    if header is None:
        raise ValueError("개찰결과 표 머리(입찰금액)를 못 찾음")
    hj = " ".join(header)
    if "투찰률" not in hj or "비고" not in hj:
        raise ValueError(f"개찰결과 표 머리가 예상과 다름: {hj[:80]}")
    i_amt = next(i for i, c in enumerate(header) if "입찰금액" in c)
    i_rate = next(i for i, c in enumerate(header) if "투찰률" in c)
    i_note = next(i for i, c in enumerate(header) if "비고" in c)   # 맨 끝 칸이라고 가정하지 않는다
    bids, n_invalid = [], 0
    for c in rows:
        amt, rate = _num(c[i_amt]), _num(c[i_rate])
        if amt is None or rate is None:
            continue
        if any(k in c[i_note] for k in INVALID_MARKS):
            n_invalid += 1
            continue
        bids.append((amt, rate, c[i_note]))
    bids.sort(key=lambda x: x[0])
    under = [b for b in bids if b[2] == NOTE_UNDER]
    over_lw = [b for b in bids if b[2] not in (NOTE_UNDER, NOTE_OVER)]
    cands = [b for b in bids if b[2] not in NOT_CANDIDATE]
    out.update({
        "bidder_count": len(bids),
        "n_under": len(under),
        "n_excluded": sum(1 for b in bids if b[2] == NOTE_EXCLUDED),
        "max_under_rate": max((b[1] for b in under), default=None),
        "min_over_rate": min((b[1] for b in over_lw), default=None),
        "first_rate": cands[0][1] if cands else None,
        "first_amount": cands[0][0] if cands else None,
        "first_note": cands[0][2] if cands else None,
    })
    if not bids:
        out["status"], out["note"] = "nobids", "업체 줄 없음"
    elif not cands:
        out["status"], out["note"] = "nofirst", "심사 대상 업체 없음"
    elif not (out["base_amount"] and out["presmpt_amount"]):
        out["status"], out["note"] = "noprice", "기초금액 · 예정가격 못 읽음"
    else:
        out["status"], out["note"] = "ok", None
    if n_invalid:  # 뺀 줄은 기록에 남긴다 — 실제로 생기는지 보이게
        out["note"] = (out["note"] + " · " if out["note"] else "") + f"무효 · 결격 {n_invalid}줄 뺌"
    return out


# ── 네트워크 ────────────────────────────────────────────────────────────
def _post(session, path: str, data: dict, referer: str, timeout: int = 60,
          tries: int = 3, sleep: Callable[[float], None] = time.sleep):
    last = None
    for k in range(tries):
        try:
            r = session.post(BASE + path, data=data, timeout=timeout,
                             headers={**HEADERS, "Referer": referer})
            r.raise_for_status()
            return r
        except Exception as e:  # 연결 끊김 · 5xx — 잠깐 쉬고 다시
            last = e
            sleep(2 * (k + 1))
    raise last


def fetch_list(session, d1: str, d2: str, job: str = JOB_CONSTRUCT, max_pages: int = 80,
               pause: float = 1.0, sleep: Callable[[float], None] = time.sleep) -> list[dict]:
    """개찰일 d1~d2(YYYY/MM/DD) 목록 전부. 화면이 예상과 다르면 RuntimeError."""
    url = BASE + LIST_PATH
    session.get(url, timeout=30, headers=HEADERS)
    rows, total, row = [], None, 1
    for _ in range(max_pages):
        r = _post(session, LIST_PATH, {"s_openDtm1": d1, "s_openDtm2": d2, "s_cstrtnJobGbCd": job,
                                       "s_bidNum": "", "s_bidnmKor": "", "pageSpec": "default",
                                       "targetRow": str(row)}, url, sleep=sleep)
        tot, page = parse_list(r.text)
        if tot is None:
            raise RuntimeError(f"개찰결과 목록 화면이 아님 (응답 {len(r.content)}바이트)")
        total = tot
        rows.extend(page)
        row += PAGE_ROWS
        if not page or row > total:
            break
        sleep(pause)
    seen, out = set(), []
    for x in rows:
        k = (x["bid_no"], x["bid_degree"])
        if k not in seen:
            seen.add(k)
            out.append(x)
    return out


def fetch_detail(session, bid_no: str, degree: str,
                 sleep: Callable[[float], None] = time.sleep) -> dict:
    r = _post(session, DETAIL_PATH, {"bidNum": bid_no, "bidDegree": degree},
              BASE + LIST_PATH, timeout=90, sleep=sleep)
    return parse_detail(r.text)


# ── 엔진 쪽 계산 (순수 함수) ────────────────────────────────────────────
RULE98_LIMIT = 1e10  # 예정가격 100억원 미만일 때만 98% 선


def floor_amounts(base: float, presmpt: float, a_amount: float | None, lower: float,
                  excl_base: float | None, limit: float | None = RULE98_LIMIT
                  ) -> tuple[float, float | None]:
    """(낙찰하한율선 금액, 98% 선 금액 또는 None) — 예정가격(presmpt)을 아는 경우."""
    a = a_amount or 0.0
    low = a + (presmpt - a) * lower / 100
    f98 = None
    if excl_base and (limit is None or presmpt < limit):
        f98 = 0.98 * excl_base * presmpt / base
    return low, f98


def first_delta(r: dict) -> tuple[float | None, str | None]:
    """개찰결과 한 줄 → (1순위가 실제 하한선 위 몇 %p(예정가격 대비)에 붙었나, 하한선 종류).
    하한율을 못 가리거나 앞뒤가 안 맞으면 (None, 까닭)."""
    b, p, f = r.get("base_amount"), r.get("presmpt_amount"), r.get("first_amount")
    if not (b and p and f):
        return None, "금액 없음"
    lw = infer_lower(_f(r.get("max_under_rate")), _f(r.get("min_over_rate")))
    low = f98 = None
    if lw is not None:
        low, f98 = floor_amounts(b, p, r.get("a_amount"), lw, r.get("excl_base"))
    elif r.get("excl_base") and (r.get("n_excluded") or 0) > 0 and p < RULE98_LIMIT:
        f98 = 0.98 * r["excl_base"] * p / b      # 심사제외가 있으면 98% 선이 하한선이다
    else:
        return None, "하한율 못 가림"
    floors = [x for x in (low, f98) if x is not None]
    # 98% 선을 넘지 못한 1순위가 있으면 그 공고엔 98% 기준이 없었다 — 하한율선만 본다
    if f98 is not None and f < f98 - 1 and low is not None:
        floors = [low]
        kind = "하한율"
    else:
        kind = "98%" if (f98 is not None and (low is None or f98 >= low)) else "하한율"
    floor = max(floors)
    d = (f - floor) / p * 100
    if d < -0.0005 or d > 5:
        return None, f"앞뒤 안 맞음({d:+.4f})"
    return max(d, 0.0), kind


def _f(v) -> float | None:
    return None if v is None else float(v)
