"""한국토지주택공사 (LH) 입찰공고정보 수집기.

공공데이터포털: data.go.kr 15159012 — '한국토지주택공사 입찰공고정보_GW' (자동승인)
Endpoint: https://apis.data.go.kr/B552555/OpenBidInfoList/getOpenBidInfo
  2026-12 확인: 옛 주소(openapi.ebid.lh.or.kr …OpenBidInfoList.dev)는 안내 HTML 만
  돌려줘 "LH XML parse failed" → 0건. 공공데이터포털 게이트웨이(GW) 주소로 이전.

키: LH_SERVICE_KEY (공공데이터포털 인증키, 이 API 활용신청 필요). 일 1,000 건.
응답 형식: XML.

AI 추천용 공고 값 (2026-12-15):
  기초금액(fdmtlAmt) → base_price, 낙찰자선정방법(sunjungNm) → decision_method,
  업무구분(cstrtnJobGbNm) → bid_type.
  공고 낙찰하한율은 이 API 에 없음 → 입찰공고문 본문에서 읽는다
  (collectors/lh_notice.py · scripts/lh_notice_lower.py — 추천 계산 앞 단계).
"""
from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime, timedelta
from typing import Callable

from utils.logger import get_logger

logger = get_logger("bid_collector.lh_api")

DEFAULT_BASE_URL = "https://apis.data.go.kr/B552555/OpenBidInfoList/getOpenBidInfo"

# 조회 기간을 이 일수 이하로 나눠 부른다 — 조달청 API 의 7일 상한(2026-12)과 같은
# 기간 제한이 있어도 0건이 되지 않게. 호출 수는 기간 조각 × 페이지.
WINDOW_DAYS = 7
# 한 페이지 최대 행 수 — GW 상한이 확인 전이라 널리 허용되는 100 으로 묶는다.
MAX_PAGE_SIZE = 100
# 기간 조각 하나에서 받을 최대 쪽 수 — 날짜 조건이 안 먹혀 전체 공고가 내려와도
# 한 회차가 하루 호출 한도(개발 1,000건)를 다 쓰지 않게. 넘으면 경고를 남긴다.
MAX_PAGES_PER_WINDOW = 20

_KEY_RE = re.compile(r"(serviceKey=)[^&\s'\"]+", re.I)


def _redact(msg: str) -> str:
    """오류 문구에 요청 주소가 실려도 인증키는 기록에 남기지 않는다(공개 저장소 실행 기록)."""
    return _KEY_RE.sub(r"\1***", msg or "")


def _http_get_xml(url: str, params: dict, timeout: int = 30,
                  sleep_seconds: float = 0.5) -> str:
    import requests
    import time
    headers = {"User-Agent": "Mozilla/5.0 bid-collector"}
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=timeout)
    except requests.RequestException as e:
        # 예외 문구에 serviceKey 가 든 주소가 실리므로 가린 문구로 바꿔 올린다
        raise RuntimeError(f"{type(e).__name__}: {_redact(str(e))[:300]}") from None
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}: {_redact(resp.text)[:200]}")
    time.sleep(sleep_seconds)
    return resp.text


def _is_ok(code: str | None) -> bool:
    """정상 결과코드인가 — "00"·"0000"·"INFO-000" 등 0 계열은 정상."""
    c = (code or "").strip()
    if not c:
        return True
    if c.upper().startswith("INFO-000"):
        return True
    return c.isdigit() and int(c) == 0


def _parse(xml_text: str) -> tuple[list[dict], int, str | None]:
    """XML 응답 → (item 리스트, totalCount, 오류 문구 또는 None)."""
    from xml.etree import ElementTree as ET
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        head = re.sub(r"\s+", " ", _redact(xml_text or ""))[:160]
        return [], 0, f"XML 해석 실패 — 응답 앞부분: {head}"

    total = 0
    for tc in root.iter("totalCount"):
        try:
            total = int((tc.text or "0").strip() or 0)
            break
        except (ValueError, TypeError):
            pass

    items = []
    for it in root.iter("item"):
        d = {child.tag: (child.text or "").strip() for child in it}
        if d:
            items.append(d)
    if items:
        return items, total, None

    # 목록이 비었을 때만 오류 여부를 본다:
    # 게이트웨이 형식(header/resultCode) 또는 옛 형식(cmmMsgHeader/returnReasonCode)
    code = (root.findtext(".//resultCode") or "").strip()
    msg = (root.findtext(".//resultMsg") or "").strip()
    auth = (root.findtext(".//returnAuthMsg") or "").strip()
    reason = (root.findtext(".//returnReasonCode") or "").strip()
    err_msg = (root.findtext(".//errMsg") or "").strip()
    if auth or not _is_ok(reason):
        return [], 0, f"인증·서비스 오류 {reason} {auth} {err_msg}".strip()
    if not _is_ok(code):
        return [], 0, f"결과코드 {code} {msg}".strip()
    if root.tag.lower() == "html" or root.find(".//body") is None and root.find(".//header") is None:
        head = re.sub(r"\s+", " ", _redact(xml_text or ""))[:160]
        return [], 0, f"예상 밖 응답 — 앞부분: {head}"
    return [], total, None


def _parse_xml_items(xml_text: str) -> tuple[list[dict], int]:
    """(하위 호환) item 리스트와 totalCount 만."""
    items, total, _ = _parse(xml_text)
    return items, total


_DT_PATTERNS = (
    # 20260505143000 / 202605051430
    (re.compile(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})?$"), True),
    # 20260505 14:30[:00]
    (re.compile(r"^(\d{4})(\d{2})(\d{2})\s+(\d{1,2}):(\d{2})(?::\d{2})?$"), True),
    # 2026-05-05 14:30[:00] / 2026-5-5 9:00 / 2026-05-05T14:30
    (re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})[ T]+(\d{1,2}):(\d{2})(?::\d{2}(?:\.\d+)?)?$"), True),
    # 20260505
    (re.compile(r"^(\d{4})(\d{2})(\d{2})$"), False),
    # 2026-05-05
    (re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$"), False),
)


def _normalize_date(raw: str | None) -> str:
    """LH 일시 → "YYYY-MM-DD HH:MM" (시각 없으면 "YYYY-MM-DD").

    옛 API 는 "2026/05/04 10:00"(슬래시), GW 형식은 확인 전이라 숫자형·하이픈형을 모두 받는다.
    다른 출처와 같은 모양으로 맞춰야 마감일 비교(문자열 비교)·정리 작업이 맞게 돈다.
    """
    if not raw:
        return ""
    s = raw.strip().replace("/", "-").replace(".", "-")
    for rx, has_time in _DT_PATTERNS:
        m = rx.match(s)
        if not m:
            continue
        g = m.groups()
        ymd = f"{g[0]}-{int(g[1]):02d}-{int(g[2]):02d}"
        if has_time:
            return f"{ymd} {int(g[3]):02d}:{g[4]}"
        return ymd
    return s


def _bid_type(job: str | None) -> str:
    """업무구분 → 공종. 비었거나 모르는 값은 "기타"(추천 대상 아님).
    LH 공고가 추천에 들어가므로 빈 값을 "공사"로 단정하지 않는다 (2026-12-15 타스 6차)."""
    j = (job or "").strip()
    if not j:
        return "기타"
    if "공사" in j:
        return "공사"
    if "용역" in j:
        return "용역"
    if any(k in j for k in ("물품", "구매", "제조")):
        return "물품"
    return "기타"


def _safe_int(v):
    if v in (None, "", "0"):
        return None
    try:
        n = int(float(str(v).replace(",", "")))
    except (ValueError, TypeError):
        return None
    return n or None


# LH eBid 의 공고검색 페이지 — s_bidNum query 로 공고번호 prefill 가능.
# auto-submit 은 아님 (서버가 hidden CHALLENGE 토큰 검증 의심) → 사용자가 페이지에서 검색 1-click.
LH_SEARCH_URL_TEMPLATE = (
    "https://ebid.lh.or.kr/ebid.et.tp.cmd.BidMasterListCmd.dev?s_bidNum={bid_no}"
)


def _normalize(item: dict) -> dict | None:
    bid_no = (item.get("bidNum") or "").strip()
    title = (item.get("bidnmKor") or item.get("bidNm") or "").strip()
    if not bid_no or not title:
        return None

    # 참여 지역 zoneRstrct1~4 → region 컬럼에 별도 저장 (org_name prepend 폐기)
    zones = [(item.get(f"zoneRstrct{i}") or "").strip() for i in range(1, 5)]
    zones = [z for z in zones if z]
    region = " ".join(zones) if zones else None

    return {
        "source": "lh_api",
        "bid_no": bid_no,
        "title": title,
        "org_name": "한국토지주택공사",
        "region": region,
        "contract_method": (item.get("tndrCtrctMedCd") or item.get("cntrctMthdNm") or "").strip(),
        "estimated_price": _safe_int(item.get("presmtPrc")),
        # AI 추천용 공고 실제값 (없으면 NULL — 추천 엔진이 추정 폴백)
        "base_price": _safe_int(item.get("fdmtlAmt")),
        "decision_method": (item.get("sunjungNm") or "").strip() or None,
        "open_date": _normalize_date(item.get("tndrdocAcptBgninDtm")),
        "close_date": _normalize_date(item.get("tndrdocAcptEndDtm")),
        "bid_type": _bid_type(item.get("cstrtnJobGbNm")),
        # LH eBid 검색 페이지로 공고번호 prefill 링크 — 사용자가 검색 1-click 으로 결과 도달
        "detail_url": LH_SEARCH_URL_TEMPLATE.format(bid_no=bid_no),
    }


def _windows(start: datetime, end: datetime, days: int = WINDOW_DAYS):
    """[start, end] 를 days 일 이하 조각으로 — (조각 시작, 조각 끝) 날짜."""
    cur = start
    while cur <= end:
        stop = min(cur + timedelta(days=days - 1), end)
        yield cur, stop
        cur = stop + timedelta(days=1)


def collect(
    service_key: str,
    base_url: str = DEFAULT_BASE_URL,
    page_size: int = 100,
    sleep_seconds: float = 0.5,
    lookback_days: int = 14,
    now: datetime | None = None,
    http_client: Callable[[str, dict], str] = _http_get_xml,
) -> list[dict]:
    """Fetch LH bid notices for the lookback window."""
    if not service_key:
        logger.warning("lh_api: service_key 없음 — skip")
        return []

    page_size = max(1, min(int(page_size or MAX_PAGE_SIZE), MAX_PAGE_SIZE))
    now = now or datetime.now()
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=max(int(lookback_days or 1), 1) - 1)

    raw_items: list[dict] = []
    errors: list[str] = []
    calls = 0
    for w_start, w_end in _windows(start, end):
        base_params = {
            "serviceKey": service_key,
            "numOfRows": page_size,
            "pageNo": 1,
            "tndrbidRegDtStart": w_start.strftime("%Y%m%d"),
            "tndrbidRegDtEnd": w_end.strftime("%Y%m%d"),
        }
        span = f"{base_params['tndrbidRegDtStart']}~{base_params['tndrbidRegDtEnd']}"
        try:
            xml = http_client(base_url, base_params, sleep_seconds=sleep_seconds)
            calls += 1
        except Exception as e:  # noqa: BLE001 — 문구는 _http_get_xml 에서 키를 가림
            errors.append(f"{span} 첫 페이지 실패: {_redact(str(e))[:200]}")
            continue
        items, total, err = _parse(xml)
        if err:
            errors.append(f"{span} {err}")
            continue
        raw_items.extend(items)

        pages = math.ceil(total / page_size) if total else 1
        if pages > MAX_PAGES_PER_WINDOW:
            errors.append(f"{span} 전체 {total}건 — {MAX_PAGES_PER_WINDOW}쪽"
                          f"({MAX_PAGES_PER_WINDOW * page_size}건)까지만 받음"
                          " (날짜 조건이 안 먹혔을 수 있음)")
            pages = MAX_PAGES_PER_WINDOW
        for p in range(2, pages + 1):
            try:
                xml = http_client(base_url, {**base_params, "pageNo": p},
                                  sleep_seconds=sleep_seconds)
                calls += 1
            except Exception as e:  # noqa: BLE001
                errors.append(f"{span} {p}쪽 실패: {_redact(str(e))[:200]}")
                continue
            items, _, err = _parse(xml)
            if err:
                errors.append(f"{span} {p}쪽 {err}")
                continue
            raw_items.extend(items)

    for e in errors:
        logger.warning("lh_api: %s", e)

    # 같은 공고번호가 차수별로 여러 줄이면 가장 큰 차수만 남긴다 (upsert 키가 공고번호라
    # 옛 차수가 나중에 덮어쓰지 않게). 차수가 같거나 숫자가 아니면 마감일 · 공고일이
    # 늦은 쪽을 남긴다 — 응답 순서에 기대지 않는다 (2026-12-15 타스 6차).
    best: dict[str, tuple[tuple, dict]] = {}
    for it in raw_items:
        row = _normalize(it)
        if not row:
            continue
        key = (_safe_int(it.get("bidDegree")) or 0,
               row.get("close_date") or "", row.get("open_date") or "")
        prev = best.get(row["bid_no"])
        if prev is None or key >= prev[0]:
            best[row["bid_no"]] = (key, row)
    rows = [r for _, r in best.values()]

    # 새 주소 첫 가동 점검용 요약 — 값 모양만 (키·개인정보 없음)
    if raw_items:
        jobs = Counter((it.get("cstrtnJobGbNm") or "(빈값)") for it in raw_items)
        methods = Counter((it.get("sunjungNm") or "(빈값)") for it in raw_items)
        n_base = sum(1 for r in rows if r.get("base_price"))
        n_dm = sum(1 for r in rows if r.get("decision_method"))
        sample_close = next((it.get("tndrdocAcptEndDtm") for it in raw_items
                             if it.get("tndrdocAcptEndDtm")), "")
        logger.info("lh_api 요약: 업무구분 %s", dict(jobs.most_common(8)))
        logger.info("lh_api 요약: 낙찰자선정방법 %s", dict(methods.most_common(8)))
        logger.info("lh_api 요약: 기초금액 있음 %d/%d · 선정방법 있음 %d/%d · 마감일 원형 예 %r",
                    n_base, len(rows), n_dm, len(rows), sample_close)
    logger.info("lh_api: collected %d (원자료 %d줄, 호출 %d회, 오류 %d건)",
                len(rows), len(raw_items), calls, len(errors))
    return rows
