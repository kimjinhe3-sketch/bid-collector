"""나라장터(조달청) 입찰공고정보서비스 API 수집기.

공공데이터포털: BidPublicInfoService
오퍼레이션:
  - getBidPblancListInfoThng    (물품)
  - getBidPblancListInfoServc   (용역)
  - getBidPblancListInfoCnstwk  (공사)
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Callable

from utils.logger import get_logger
from collectors.base import http_get_json, split_range, list_body

logger = get_logger("bid_collector.g2b_api")

BASE_URL = "https://apis.data.go.kr/1230000/ad/BidPublicInfoService"
# 조달청 공지(2026-11-10): 전체 오퍼레이션 요청 조회기간 1개월 → 7일. 넘으면 나눠 묻는다.
MAX_RANGE_DAYS = 7

OPERATIONS: dict[str, tuple[str, str]] = {
    "g2b_api_thng":    ("getBidPblancListInfoThng",    "물품"),
    "g2b_api_servc":   ("getBidPblancListInfoServc",   "용역"),
    "g2b_api_cnstwk":  ("getBidPblancListInfoCnstwk",  "공사"),
    "g2b_api_frgcpt":  ("getBidPblancListInfoFrgcpt",  "외자"),
    # 기타(Etc) = 대학/지자체/기관이 직접 올리는 민간/민간위탁/기타 공고.
    # 누리장터(nuri.g2b.go.kr)에 등재되는 민간수요자 공고와 가장 유사한 카테고리.
    "g2b_api_etc":     ("getBidPblancListInfoEtc",     "기타"),
}


def _yesterday_range(now: datetime | None = None, lookback_days: int = 1) -> tuple[str, str]:
    now = now or datetime.now()
    end = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(seconds=1)
    start = (end - timedelta(days=lookback_days - 1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    fmt = "%Y%m%d%H%M"
    return start.strftime(fmt), end.strftime(fmt)


def _safe_float(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (ValueError, TypeError):
        return None


def _safe_int(v) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(float(v))
    except (ValueError, TypeError):
        return None


def _normalize(item: dict, source: str, bid_type: str) -> dict | None:
    bid_no = item.get("bidNtceNo") or item.get("bidNtceNoCombo")
    title = item.get("bidNtceNm")
    if not bid_no or not title:
        return None
    ord_no = item.get("bidNtceOrd") or ""
    bid_no_full = f"{bid_no}-{ord_no}" if ord_no else str(bid_no)
    # 지역: 우선순위 — 참가가능지역 > 수요기관지역 > 공고기관지역
    # G2B API 표준 필드. 시도 단위 ("서울특별시", "경기도", "전국" 등)
    region = (item.get("prtcptPsblRgnNm")
              or item.get("dmndInsttRgnNm")
              or item.get("ntceInsttRgnNm")
              or None)
    return {
        "source": source,
        "bid_no": bid_no_full,
        "title": title.strip(),
        "org_name": item.get("ntceInsttNm") or item.get("dminsttNm"),
        "region": region,
        "contract_method": item.get("cntrctCnclsMthdNm"),
        "estimated_price": _safe_int(item.get("presmptPrce") or item.get("asignBdgtAmt")),
        "open_date": item.get("bidNtceDt"),
        # 마감일 비어있으면 개찰일 (opengDt) 로 fallback. g2b_api_etc 카테고리는
        # bidClseDt 가 100% 비어있어서 opengDt 가 사실상 유일한 일정 정보.
        "close_date": item.get("bidClseDt") or item.get("opengDt"),
        "bid_type": bid_type,
        "detail_url": item.get("bidNtceDtlUrl") or item.get("bidNtceUrl"),
        # 낙찰하한율 — 공고 응답에 실제값 포함 (AI 추천 정확도용, 2026-08-19)
        "win_lower_rate": _safe_float(item.get("sucsfbidLwltRate")),
        # 낙찰자 결정방식 (적격심사제/협상/최저가/수의 등) — 추천 대상 판별용 (2026-08-21)
        "decision_method": item.get("sucsfbidMthdNm"),
    }


def fetch_operation(
    service_key: str,
    operation: str,
    bid_type: str,
    source: str,
    inqry_bgn: str,
    inqry_end: str,
    page_size: int = 100,
    sleep_seconds: float = 1.5,
    http_client: Callable = http_get_json,
) -> list[dict]:
    """Fetch all pages for a single operation. Returns normalized rows."""
    url = f"{BASE_URL}/{operation}"
    base_params = {
        "serviceKey": service_key,
        "pageNo": 1,
        "numOfRows": page_size,
        "inqryDiv": 1,
        "inqryBgnDt": inqry_bgn,
        "inqryEndDt": inqry_end,
        "type": "json",
    }

    rows: list[dict] = []
    try:
        first = http_client(url, {**base_params, "pageNo": 1}, sleep_seconds=sleep_seconds)
    except Exception:
        logger.exception("g2b_api first-page failed: op=%s", operation)
        return rows

    body = list_body(logger, f"g2b_api {operation}", first, inqry_bgn, inqry_end)
    if body is None:
        return rows
    total = int(body.get("totalCount") or 0)
    items = _extract_items(body)
    rows.extend(r for r in (_normalize(i, source, bid_type) for i in items) if r)

    if total <= page_size:
        logger.info("g2b_api %s: fetched %d/%d", operation, len(rows), total)
        return rows

    total_pages = math.ceil(total / page_size)
    for page_no in range(2, total_pages + 1):
        try:
            data = http_client(url, {**base_params, "pageNo": page_no}, sleep_seconds=sleep_seconds)
        except Exception:
            logger.exception("g2b_api page failed: op=%s pageNo=%d", operation, page_no)
            continue
        body = list_body(logger, f"g2b_api {operation} p{page_no}", data, inqry_bgn, inqry_end)
        if body is None:
            continue
        items = _extract_items(body)
        rows.extend(r for r in (_normalize(i, source, bid_type) for i in items) if r)

    logger.info("g2b_api %s: fetched %d/%d across %d pages",
                operation, len(rows), total, total_pages)
    return rows


def _extract_items(body: dict) -> list[dict]:
    items = body.get("items")
    if items is None:
        return []
    if isinstance(items, list):
        return items
    if isinstance(items, dict):
        inner = items.get("item")
        if isinstance(inner, list):
            return inner
        if isinstance(inner, dict):
            return [inner]
    return []


BSIS_OPERATIONS = (  # 기초금액·복수예가 범위 — 공고와 별도 오퍼레이션 (물품/용역/공사)
    "getBidPblancListInfoThngBsisAmount",
    "getBidPblancListInfoServcBsisAmount",
    "getBidPblancListInfoCnstwkBsisAmount",
)


def fetch_base_amounts(
    service_key: str,
    inqry_bgn: str,
    inqry_end: str,
    page_size: int = 999,
    sleep_seconds: float = 0.2,
    http_client: Callable = http_get_json,
) -> dict[str, dict]:
    """공고번호("no-ord") → {base_price, prc_rng_bgn, prc_rng_end}."""
    out: dict[str, dict] = {}
    for op in BSIS_OPERATIONS:
        url = f"{BASE_URL}/{op}"
        params = {
            "serviceKey": service_key, "pageNo": 1, "numOfRows": page_size,
            "inqryDiv": 1, "inqryBgnDt": inqry_bgn, "inqryEndDt": inqry_end, "type": "json",
        }
        try:
            first = http_client(url, params, sleep_seconds=sleep_seconds)
        except Exception:
            logger.exception("bsis first page failed: %s", op)
            continue
        body = list_body(logger, f"g2b bsis {op}", first, inqry_bgn, inqry_end)
        if body is None:
            continue
        total = int(body.get("totalCount") or 0)
        pages = min(math.ceil(total / page_size) if total else 0, 30) or 1
        items = _extract_items(body)
        for page_no in range(2, pages + 1):
            try:
                data = http_client(url, {**params, "pageNo": page_no}, sleep_seconds=sleep_seconds)
                body_p = list_body(logger, f"g2b bsis {op} p{page_no}", data, inqry_bgn, inqry_end)
                if body_p is not None:
                    items += _extract_items(body_p)
            except Exception:
                logger.exception("bsis page failed: %s p=%d", op, page_no)
        for it in items:
            no = it.get("bidNtceNo")
            if not no:
                continue
            ord_no = it.get("bidNtceOrd") or ""
            key = f"{no}-{ord_no}" if ord_no else str(no)
            out[key] = {
                "base_price": _safe_int(it.get("bssamt")),
                "prc_rng_bgn": _safe_float(it.get("rsrvtnPrceRngBgnRate")),
                "prc_rng_end": _safe_float(it.get("rsrvtnPrceRngEndRate")),
            }
    logger.info("g2b bsis amounts: %d 공고", len(out))
    return out


def collect_all(
    service_key: str,
    page_size: int = 100,
    sleep_seconds: float = 1.5,
    lookback_days: int = 1,
    now: datetime | None = None,
    http_client: Callable = http_get_json,
) -> list[dict]:
    """Collect bids across all operations for the lookback window.

    5개 오퍼레이션(물품/용역/공사/외자/기타)을 ThreadPoolExecutor 로 병렬 실행 →
    sequential 대비 약 5배 빠름. 각 오퍼레이션 내부에선 페이지 sequential.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    inqry_bgn, inqry_end = _yesterday_range(now, lookback_days)
    logger.info("g2b_api collection range: %s ~ %s", inqry_bgn, inqry_end)
    # 조달청 조회기간 상한(7일)을 넘으면 나눠 묻는다 — 7일 이하면 지금처럼 한 번.
    chunks = split_range(inqry_bgn, inqry_end, MAX_RANGE_DAYS)
    if len(chunks) > 1:
        logger.info("g2b_api 조회기간 %d일 상한으로 %d번 나눠 조회: %s",
                    MAX_RANGE_DAYS, len(chunks), chunks)

    all_rows: list[dict] = []
    op_items = list(OPERATIONS.items())

    def _one(source: str, operation: str, bid_type: str) -> list[dict]:
        rows: list[dict] = []
        for c_bgn, c_end in chunks:
            try:
                rows.extend(fetch_operation(
                    service_key=service_key,
                    operation=operation,
                    bid_type=bid_type,
                    source=source,
                    inqry_bgn=c_bgn,
                    inqry_end=c_end,
                    page_size=page_size,
                    sleep_seconds=sleep_seconds,
                    http_client=http_client,
                ))
            except Exception:
                logger.exception("g2b_api operation crashed: %s (%s~%s)", operation, c_bgn, c_end)
        return rows

    with ThreadPoolExecutor(max_workers=len(op_items)) as pool:
        futures = [
            pool.submit(_one, source, operation, bid_type)
            for source, (operation, bid_type) in op_items
        ]
        for fut in as_completed(futures):
            all_rows.extend(fut.result())

    # 기초금액·예가범위 병합 (실패해도 공고 수집엔 영향 없음)
    try:
        bsis: dict[str, dict] = {}
        for c_bgn, c_end in chunks:
            bsis.update(fetch_base_amounts(service_key, c_bgn, c_end,
                                           page_size=page_size, sleep_seconds=sleep_seconds,
                                           http_client=http_client))
        hit = 0
        for r in all_rows:
            b = bsis.get(r["bid_no"])
            if b:
                r.update(b)
                hit += 1
        logger.info("g2b bsis merge: %d/%d 공고에 기초금액 결합", hit, len(all_rows))
    except Exception:
        logger.exception("bsis merge failed — 공고 수집은 정상 진행")
    return all_rows
