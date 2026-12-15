# -*- coding: utf-8 -*-
"""LH 입찰공고문 낙찰하한율 읽기 → lh_notice_lower 캐시 (2026-12-15).

추천 계산 바로 앞에서 돈다(.github/workflows/recommend.yml). 대상은 추천 엔진이 볼
LH 공고와 같다 — 마감 전 · 공사/물품/용역 · 추정가격 있음 · 낙찰자선정방법에 '적격'.

- 처음 보는 공고: 전자조달 목록 → 상세 → 입찰공고문을 받아 하한율을 읽는다(요청 3번).
- 이미 읽은 공고: RECHECK_HOURS 마다 목록만 다시 보고, 차수(정정·재공고)가 바뀌었거나
  읽기 판(lh_notice.PARSER_VERSION)이 올랐을 때만 공고문을 다시 받는다.
- 실패(error)는 연속 MAX_TRIES 번까지 실행마다 다시, 그 뒤로는 RECHECK_HOURS 마다.
  전에 읽어 둔 값은 실패해도 지키되, 차수가 바뀐 것을 본 뒤의 실패면 옛 값을 버린다
  (정정공고에서 하한율이 바뀌었을 수 있다).
- 한 실행에 MAX_CHECKS 건 · BUDGET_SEC 초까지만 본다(마감이 가까운 것부터) — 전자조달
  부하 · 실행 시간 상한. 남은 것은 다음 실행이 잇는다. 연속 CONSEC_FAIL_STOP 건이 실패하면
  전자조달 접속 문제로 보고 그 실행은 멈춘다.

추천 엔진은 status='ok' 이고 마지막 확인이 lh_notice.FRESH_HOURS 안인 값만 쓴다
(load_active_bids). 값을 못 읽은 LH 공고는 추천하지 않는다.

Usage (DATABASE_URL 필요 — Actions):
    python -m scripts.lh_notice_lower
"""
from __future__ import annotations

import os
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Callable

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from collectors import lh_notice  # noqa: E402
from scripts.recommend_engine import BID_TYPE_MAP, _conn  # noqa: E402

RECHECK_HOURS = 18  # 23:30 안전망에서 본 공고를 다음 날 20시대 실행이 다시 보게 — 예약 실행이 늦게 떠도
MAX_TRIES = 5
MAX_CHECKS = 150
BUDGET_SEC = 6 * 60  # 한 건이 최악 4분 남짓(재시도 · 시간 초과) — 단계 제한 12분 안에 끝나게
PAUSE = 1.0
CONSEC_FAIL_STOP = 5  # 연속 실패가 이만큼이면 접속 문제 — 남은 공고를 두드리지 않고 멈춘다

UPSERT_SQL = (
    "INSERT INTO lh_notice_lower (bid_no, bid_degree, job_code, lower_rate, status, "
    "  file_name, note, parser_ver, tries, a_amount, excl_base, rule98_eok, checked_at) "
    "VALUES (%(bid_no)s, %(bid_degree)s, %(job_code)s, %(lower_rate)s, %(status)s, "
    "  %(file_name)s, %(note)s, %(parser_ver)s, %(tries)s, %(a_amount)s, %(excl_base)s, "
    "  %(rule98_eok)s, NOW()) "
    "ON CONFLICT (bid_no) DO UPDATE SET bid_degree=EXCLUDED.bid_degree, "
    "  job_code=EXCLUDED.job_code, lower_rate=EXCLUDED.lower_rate, status=EXCLUDED.status, "
    "  file_name=EXCLUDED.file_name, note=EXCLUDED.note, parser_ver=EXCLUDED.parser_ver, "
    "  tries=EXCLUDED.tries, a_amount=EXCLUDED.a_amount, excl_base=EXCLUDED.excl_base, "
    "  rule98_eok=EXCLUDED.rule98_eok, checked_at=NOW()"
)


def kst_today() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=9)).date().isoformat()


def load_targets(cur) -> list[str]:
    """추천 엔진이 볼 LH 공고(마감이 가까운 순)."""
    cur.execute(
        "SELECT bid_no FROM bid_announcements "
        "WHERE source = 'lh_api' AND estimated_price > 0 AND bid_type = ANY(%s) "
        "  AND decision_method LIKE '%%적격%%' "
        "  AND close_date IS NOT NULL AND SUBSTR(REPLACE(close_date,'/','-'),1,10) >= %s "
        "ORDER BY close_date, bid_no",
        (list(BID_TYPE_MAP), kst_today()))
    return [r["bid_no"] for r in cur.fetchall()]


def load_cache(cur, bid_nos: list[str]) -> dict[str, dict]:
    if not bid_nos:
        return {}
    cur.execute("SELECT * FROM lh_notice_lower WHERE bid_no = ANY(%s)", (bid_nos,))
    return {r["bid_no"]: dict(r) for r in cur.fetchall()}


def needs_check(row: dict | None, now: datetime) -> bool:
    if row is None:
        return True
    if row.get("parser_ver") != lh_notice.PARSER_VERSION and row.get("status") != "error":
        return True  # 읽는 법이 바뀌었다 — 공고문을 다시 읽는다
    if row.get("status") == "error" and (row.get("tries") or 0) < MAX_TRIES:
        return True
    return now - row["checked_at"] >= timedelta(hours=RECHECK_HOURS)


def process(bid: str, prev: dict | None,
            fetch: Callable[[str, dict | None], dict]) -> tuple[dict | None, str]:
    """공고 하나 확인 → (캐시에 쓸 줄, 없으면 None · 집계 이름)."""
    try:
        res = fetch(bid, prev)
    except Exception as e:  # 연결 끊김 · 차단 · 형식 변화 — 다음 실행에 다시
        degree = getattr(e, "degree", None)
        if (prev and prev.get("status") != "error"
                and (degree is None or degree == prev.get("bid_degree"))):
            return None, "error"  # 전에 읽어 둔 값(같은 차수)은 지킨다
        old_tries = (prev.get("tries") or 0) if prev and prev.get("status") == "error" else 0
        return {"bid_no": bid,
                "bid_degree": degree or (prev.get("bid_degree") if prev else None),
                "job_code": getattr(e, "code", None) or (prev.get("job_code") if prev else None),
                "lower_rate": None, "status": "error", "file_name": None,
                "note": f"{type(e).__name__}: {str(e)[:160]}",
                "parser_ver": None, "tries": old_tries + 1,
                "a_amount": None, "excl_base": None, "rule98_eok": None}, "error"
    row = {"a_amount": None, "excl_base": None, "rule98_eok": None, **res,
           "bid_no": bid, "tries": 0}
    return row, res["status"]


def main() -> int:
    import requests

    session = requests.Session()
    conn = _conn()
    now = datetime.now(timezone.utc)
    started = time.monotonic()
    try:
        with conn.cursor() as cur:
            cur.execute(lh_notice.DDL)
            conn.commit()
            targets = load_targets(cur)
            cache = load_cache(cur, targets)
            todo = [b for b in targets if needs_check(cache.get(b), now)][:MAX_CHECKS]
            print(f"[lh_notice_lower] 대상 {len(targets)}건 · 이번에 확인 {len(todo)}건")

            def fetch(bid, prev):
                return lh_notice.fetch_notice_lower(session, bid, prev, pause=PAUSE)

            stat: Counter = Counter()
            done, slow, consec = 0, [], 0
            for bid in todo:
                if time.monotonic() - started > BUDGET_SEC:
                    print(f"[lh_notice_lower] 시간 한도 {BUDGET_SEC}초 — {len(todo) - done}건은 "
                          "다음 실행에")
                    break
                t0 = time.monotonic()
                row, key = process(bid, cache.get(bid), fetch)
                if time.monotonic() - t0 > 10:
                    slow.append(round(time.monotonic() - t0))
                done += 1
                stat[key] += 1
                if row is not None:
                    cur.execute(UPSERT_SQL, row)
                    conn.commit()  # 한 건씩 — 중간에 끊겨도 된 데까지 남는다
                if key == "error" and stat["error"] <= 3:
                    note = row["note"] if row else "이전 값 유지"
                    print(f"[lh_notice_lower] {bid} 실패 — {note}")
                consec = consec + 1 if key == "error" else 0
                if consec >= CONSEC_FAIL_STOP:
                    print(f"[lh_notice_lower] 연속 {consec}건 실패 — 전자조달 접속 문제로 보고 "
                          f"멈춤({len(todo) - done}건은 다음 실행에)")
                    break
                time.sleep(PAUSE)
            print(f"[lh_notice_lower] 이번 확인 결과 {dict(stat)} · "
                  f"{time.monotonic() - started:.0f}초"
                  + (f" · 10초 넘은 건 {len(slow)}건(최대 {max(slow)}초)" if slow else ""))

            if targets:
                cur.execute(
                    "SELECT status, COUNT(*) AS n FROM lh_notice_lower "
                    "WHERE bid_no = ANY(%s) GROUP BY status ORDER BY status", (targets,))
                by_status = {r["status"]: r["n"] for r in cur.fetchall()}
                cur.execute(
                    "SELECT lower_rate, COUNT(*) AS n FROM lh_notice_lower "
                    "WHERE bid_no = ANY(%s) AND status = 'ok' GROUP BY lower_rate "
                    "ORDER BY lower_rate", (targets,))
                rates = {f"{float(r['lower_rate']):g}%": r["n"] for r in cur.fetchall()}
                print(f"[lh_notice_lower] 대상 공고 상태 {by_status} · 하한율 {rates}")
                cur.execute(
                    "SELECT COUNT(*) AS n FROM lh_notice_lower "
                    "WHERE bid_no = ANY(%s) AND status = 'ok' "
                    "  AND checked_at < NOW() - (%s * INTERVAL '1 hour')",
                    (targets, lh_notice.FRESH_HOURS))
                stale = cur.fetchall()[0]["n"]
                if stale:
                    print(f"::warning::LH 공고문 하한율 {stale}건이 {lh_notice.FRESH_HOURS}시간 넘게 "
                          "다시 확인되지 않아 추천에서 빠집니다 — 전자조달 접속을 확인하세요")
            if done and stat["error"] == done:
                print("::warning::LH 공고문을 한 건도 읽지 못했습니다 — 전자조달 접속을 확인하세요")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
