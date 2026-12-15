import time
from datetime import datetime, timedelta

import requests

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 30


def http_get_json(
    url: str,
    params: dict,
    timeout: int = DEFAULT_TIMEOUT,
    sleep_seconds: float = 1.5,
    user_agent: str = DEFAULT_UA,
    max_retries: int = 1,
) -> dict:
    # Use wildcard Accept — 일부 한국 공공 API(KEPCO)가 application/json을
    # 거부 (실제 응답이 text/plain이라도 JSON 본문을 포함).
    headers = {"User-Agent": user_agent, "Accept": "*/*"}
    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
            time.sleep(sleep_seconds)
            return data
        except Exception as e:
            last_err = e
            if attempt < max_retries:
                time.sleep(sleep_seconds * (attempt + 1))
    raise RuntimeError(f"http_get_json failed after retries: {last_err}") from last_err


def http_get_text(
    url: str,
    params: dict | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    sleep_seconds: float = 1.5,
    user_agent: str = DEFAULT_UA,
    max_retries: int = 1,
) -> str:
    headers = {"User-Agent": user_agent}
    last_err: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = requests.get(url, params=params or {}, headers=headers, timeout=timeout)
            resp.raise_for_status()
            text = resp.text
            time.sleep(sleep_seconds)
            return text
        except Exception as e:
            last_err = e
            if attempt < max_retries:
                time.sleep(sleep_seconds * (attempt + 1))
    raise RuntimeError(f"http_get_text failed after retries: {last_err}") from last_err


def split_range(inqry_bgn: str, inqry_end: str, max_days: int) -> list:
    """'YYYYMMDDHHMM' 조회 구간을 max_days 일 이하 조각으로 나눈다(겹침 없이 시간 순).

    조달청 오픈API는 2026-11-10(입찰공고) · 2026-11-11(민간입찰공고)부터 한 번에 물을 수 있는
    조회기간을 7일로 줄였다(공공데이터포털 공지). 7일을 넘겨 물으면 목록 없이 답이 와
    예외 없이 0건이 되므로, 긴 구간은 이 함수로 나눠 묻는다. 7일 이하면 조각은 하나다.
    """
    if max_days < 1:
        raise ValueError("max_days must be >= 1")
    fmt = "%Y%m%d%H%M"
    start = datetime.strptime(inqry_bgn, fmt)
    end = datetime.strptime(inqry_end, fmt)
    chunks = []
    while start <= end:
        chunk_end = min(start + timedelta(days=max_days) - timedelta(minutes=1), end)
        chunks.append((start.strftime(fmt), chunk_end.strftime(fmt)))
        start = chunk_end + timedelta(minutes=1)
    return chunks


def list_body(logger, tag: str, data, inqry_bgn: str, inqry_end: str):
    """응답에서 목록 묶음(response.body)을 꺼낸다. 없거나 모양이 다르면 경고를 남기고 None.

    조달청은 조회기간 초과 같은 오류도 HTTP 200 으로 돌려보내 예외가 나지 않는다 —
    이 경고가 없으면 「0건」과 구별되지 않는다(2026-11-11~12-15 한 달간 그렇게 묻혔다).
    결과 코드가 00이 아닌데 묶음은 있으면 경고만 남기고 묶음을 돌려준다(들어온 공고를 버리지 않는다).
    """
    resp = data.get("response") if isinstance(data, dict) else None
    body = resp.get("body") if isinstance(resp, dict) else None
    header = resp.get("header") if isinstance(resp, dict) else None
    if not isinstance(body, dict):
        logger.warning("%s: 목록 없는 응답 (%s~%s) — %s",
                       tag, inqry_bgn, inqry_end, str(data)[:300])
        return None
    code = str(header.get("resultCode", "00")) if isinstance(header, dict) else "00"
    if code != "00":
        logger.warning("%s: 결과 코드 %s (%s~%s) — %s",
                       tag, code, inqry_bgn, inqry_end, str(header)[:200])
    return body
