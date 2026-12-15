# -*- coding: utf-8 -*-
"""LH 전자조달 개찰결과(시설공사) → lh_open_results (2026-12-15).

추천 계산 바로 앞에서 돈다(.github/workflows/recommend.yml). 추천 엔진은 같은 공종의 과거
1순위가 실제 하한선(낙찰하한율선 · 98% 선 중 높은 쪽) 위 얼마에 붙었는지를 이 표로 잰다
(collectors/lh_open.py 첫머리).

- 개찰일 최근 DAYS 일 목록을 10건씩 넘겨 보고, 표에 없는 공고(공개 · 참가 1개사 이상)만
  상세를 받는다 — 개찰이 끝난 결과의 1순위 투찰금액은 바뀌지 않는다.
- 한 실행에 MAX_DETAILS 건 · BUDGET_SEC 초까지만 받는다(전자조달 부하 · 실행 시간 상한). 한 번도
  안 받은 공고를 먼저(오래된 것부터), 오류였던 줄은 RETRY_HOURS 가 지난 것만 맨 뒤에 다시 받는다 —
  깨진 옛 줄이 연속 실패 멈춤(CONSEC_FAIL_STOP)을 먼저 일으켜 새 결과를 막지 않게(타스 10차).
  남은 것은 다음 실행이 잇는다.
- 처음 채울 때(또는 다시 채울 때)는 LH_OPEN_BACKFILL=1 — 기간 · 건수 · 시간을 넓힌다.

Usage (DATABASE_URL 필요 — Actions):
    python -m scripts.lh_open_results
"""
from __future__ import annotations

import os
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from collectors import lh_open  # noqa: E402
from scripts.recommend_engine import _conn  # noqa: E402

DAYS = 21
MAX_DETAILS = 60
BUDGET_SEC = 6 * 60
BACKFILL = {"DAYS": 150, "MAX_DETAILS": 500, "BUDGET_SEC": 22 * 60}
PAUSE = 1.0
CONSEC_FAIL_STOP = 5
RETRY_HOURS = 20

COLS = ("bid_no", "bid_degree", "job_code", "med_code", "sel_code", "title", "open_dt",
        "base_amount", "presmpt_amount", "a_amount", "excl_base", "bidder_count", "n_under",
        "n_excluded", "max_under_rate", "min_over_rate", "first_rate", "first_amount",
        "first_note", "status", "note", "parser_ver")
UPSERT_SQL = (
    f"INSERT INTO lh_open_results ({', '.join(COLS)}, fetched_at) "
    f"VALUES ({', '.join(f'%({c})s' for c in COLS)}, NOW()) "
    "ON CONFLICT (bid_no, bid_degree) DO UPDATE SET "
    + ", ".join(f"{c}=EXCLUDED.{c}" for c in COLS if c not in ("bid_no", "bid_degree"))
    + ", fetched_at=NOW()"
)
# 다시 받을 것 — 오류였던 줄 · 읽기 판이 오른 줄
RETRY_STATUSES = ("error",)


def kst_now() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=9)


def to_row(listed: dict, detail: dict) -> dict:
    row = {c: None for c in COLS}
    row.update({k: v for k, v in detail.items() if k in COLS})
    for c in ("bid_no", "bid_degree", "job_code", "med_code", "sel_code"):
        row[c] = listed.get(c)
    for c in ("base_amount", "presmpt_amount", "a_amount", "excl_base", "first_amount"):
        if row[c] is not None:
            row[c] = int(row[c])
    row["parser_ver"] = lh_open.PARSER_VERSION
    return row


def main() -> int:
    import requests

    days, max_details, budget = DAYS, MAX_DETAILS, BUDGET_SEC
    if os.environ.get("LH_OPEN_BACKFILL") == "1":
        days, max_details, budget = BACKFILL["DAYS"], BACKFILL["MAX_DETAILS"], BACKFILL["BUDGET_SEC"]
    started = time.monotonic()
    session = requests.Session()
    d2 = kst_now().date()
    d1 = d2 - timedelta(days=days)
    listed = lh_open.fetch_list(session, d1.strftime("%Y/%m/%d"), d2.strftime("%Y/%m/%d"),
                                pause=PAUSE)
    if not listed:  # 넉 달 치 실측으로 3주에 수십 건 — 0건이면 접속 · 화면 변화를 의심한다
        print(f"::warning::LH 개찰결과 목록이 0건입니다(개찰일 {d1}~{d2}) — 전자조달 접속 · 화면을 확인하세요")
    targets = [r for r in listed if r["open_flag"] == "Y" and r["count"] > 0]
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(lh_open.DDL)
            conn.commit()
            have: dict = {}
            if targets:  # 빈 목록이면 묻지 않는다(목록이 비는 날 · 접속 실패)
                cur.execute("SELECT bid_no, bid_degree, status, parser_ver, fetched_at "
                            "FROM lh_open_results WHERE bid_no = ANY(%s)",
                            ([r["bid_no"] for r in targets],))
                have = {(r["bid_no"], r["bid_degree"]): r for r in cur.fetchall()}
            retry_before = datetime.now(timezone.utc) - timedelta(hours=RETRY_HOURS)
            new, retry = [], []
            for r in targets:
                h = have.get((r["bid_no"], r["bid_degree"]))
                if h is None or h["parser_ver"] != lh_open.PARSER_VERSION:
                    new.append(r)
                elif h["status"] in RETRY_STATUSES and (h.get("fetched_at") is None
                                                        or h["fetched_at"] < retry_before):
                    retry.append(r)
            order = lambda r: (r["bid_no"], r["bid_degree"])  # noqa: E731
            todo = (sorted(new, key=order) + sorted(retry, key=order))[:max_details]
            print(f"[lh_open_results] 개찰일 {d1}~{d2} 시설공사 {len(listed)}건 · 공개 · 참가 있음 "
                  f"{len(targets)}건 · 이번에 받을 것 {len(todo)}건(새 {len(new)} · 다시 {len(retry)})")
            stat: Counter = Counter()
            consec, done = 0, 0
            for r in todo:
                if time.monotonic() - started > budget:
                    print(f"[lh_open_results] 시간 한도 {budget}초 — {len(todo) - done}건은 다음 실행에")
                    break
                time.sleep(PAUSE)
                try:
                    detail = lh_open.fetch_detail(session, r["bid_no"], r["bid_degree"])
                    consec = 0
                except Exception as e:  # 연결 끊김 · 화면 변화 — 다음 실행에 다시
                    detail = {"status": "error", "note": f"{type(e).__name__}: {str(e)[:160]}"}
                    consec += 1
                    if stat["error"] < 3:
                        print(f"[lh_open_results] {r['bid_no']}-{r['bid_degree']} 실패 — {detail['note']}")
                row = to_row(r, detail)
                cur.execute(UPSERT_SQL, row)
                conn.commit()  # 한 건씩 — 중간에 끊겨도 된 데까지 남는다
                stat[row["status"]] += 1
                done += 1
                if consec >= CONSEC_FAIL_STOP:
                    print(f"[lh_open_results] 연속 {consec}건 실패 — 전자조달 접속 문제로 보고 멈춤")
                    break
            print(f"[lh_open_results] 이번 결과 {dict(stat)} · {time.monotonic() - started:.0f}초")
            cur.execute("SELECT status, COUNT(*) AS n FROM lh_open_results GROUP BY status "
                        "ORDER BY status")
            print(f"[lh_open_results] 표 전체 {[(x['status'], x['n']) for x in cur.fetchall()]}")
            cur.execute("SELECT title FROM lh_open_results WHERE status = 'ok'")
            trades = Counter(lh_open.trade_of(x["title"]) for x in cur.fetchall())
            print(f"[lh_open_results] 공종별 1순위 있는 건 {dict(trades.most_common())}")
            if done and stat["error"] == done:
                print("::warning::LH 개찰결과를 한 건도 읽지 못했습니다 — 전자조달 접속을 확인하세요")
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
