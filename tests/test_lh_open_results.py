"""LH 개찰결과 모으기(scripts/lh_open_results.py, 2026-12-15) — DB · 네트워크 없이."""
from datetime import timedelta

from collectors import lh_open as O
from scripts import lh_open_results as M


def _listed(bid, deg="00", flag="Y", count=100, sel="10"):
    return {"bid_no": bid, "bid_degree": deg, "open_flag": flag, "status_code": "5",
            "med_code": "20", "count": count, "job_code": "10", "sel_code": sel}


def _ok_detail(title="○○ 아파트 정보통신공사"):
    return {"title": title, "open_dt": "2026/12/15 14:00", "base_amount": 8_343_731_000.0,
            "presmpt_amount": 8_327_629_000.0, "a_amount": 562_594_486.0,
            "excl_base": 7_557_035_595.0, "bidder_count": 928, "n_under": 71, "n_excluded": 277,
            "max_under_rate": 87.49, "min_over_rate": 87.498, "first_rate": 87.947,
            "first_amount": 7_391_759_395.0, "first_note": "", "status": "ok", "note": None}


class _FakeDB:
    """lh_open_results 표 흉내 — main 이 쓰는 SQL 만 받는다."""

    def __init__(self, store=None):
        self.store = dict(store or {})
        self.queries = []

    def cursor(self):
        db = self

        class Cur:
            rows = []

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                s = " ".join(sql.split())
                db.queries.append(s)
                if s.startswith("CREATE TABLE"):
                    self.rows = []
                elif "WHERE bid_no = ANY(%s)" in s:
                    assert params and params[0], "빈 목록으로 묻지 않는다"
                    self.rows = [v for (b, d), v in db.store.items() if b in params[0]]
                elif s.startswith("INSERT INTO lh_open_results"):
                    assert set(params) == set(M.COLS)
                    db.store[(params["bid_no"], params["bid_degree"])] = dict(params)
                elif s.startswith("SELECT status, COUNT(*)"):
                    from collections import Counter
                    c = Counter(v["status"] for v in db.store.values())
                    self.rows = [{"status": k, "n": n} for k, n in sorted(c.items())]
                elif s.startswith("SELECT title FROM lh_open_results"):
                    self.rows = [{"title": v["title"]} for v in db.store.values()
                                 if v["status"] == "ok"]
                else:
                    raise AssertionError(s[:80])

            def fetchall(self):
                return self.rows

        return Cur()

    def commit(self):
        pass

    def close(self):
        pass


def _run(monkeypatch, capsys, db, listed, detail):
    seen = {}

    def fetch_list(session, d1, d2, pause=0, **kw):
        seen["range"] = (d1, d2)
        return listed

    monkeypatch.setattr(M, "_conn", lambda: db)
    monkeypatch.setattr(M, "PAUSE", 0)
    monkeypatch.setattr(O, "fetch_list", fetch_list)
    monkeypatch.setattr(O, "fetch_detail", detail)
    assert M.main() == 0
    return capsys.readouterr().out, seen


def test_upsert_sql_covers_every_column():
    for c in M.COLS:
        assert f"%({c})s" in M.UPSERT_SQL
    assert "bid_no=EXCLUDED" not in M.UPSERT_SQL and "bid_degree=EXCLUDED" not in M.UPSERT_SQL


def test_to_row_casts_amounts_and_keeps_list_codes():
    row = M.to_row(_listed("2604458"), _ok_detail())
    assert set(row) == set(M.COLS)
    assert row["first_amount"] == 7_391_759_395 and isinstance(row["base_amount"], int)
    assert (row["job_code"], row["med_code"], row["sel_code"]) == ("10", "20", "10")
    assert row["parser_ver"] == O.PARSER_VERSION
    err = M.to_row(_listed("2604459"), {"status": "error", "note": "끊김"})
    assert err["status"] == "error" and err["first_amount"] is None and err["title"] is None


def test_main_empty_list_does_not_query(monkeypatch, capsys):
    db = _FakeDB()
    out, _ = _run(monkeypatch, capsys, db, [], lambda *a, **k: _ok_detail())
    assert "이번에 받을 것 0건" in out
    assert "::warning::LH 개찰결과 목록이 0건" in out
    assert not any("ANY(%s)" in q for q in db.queries)


def test_main_fetches_new_error_and_old_version_only(monkeypatch, capsys):
    store = {("2604001", "00"): {**M.to_row(_listed("2604001"), _ok_detail())},
             ("2604002", "00"): {**M.to_row(_listed("2604002"), {"status": "error"})},
             ("2604003", "00"): {**M.to_row(_listed("2604003"), _ok_detail()), "parser_ver": 0}}
    listed = [_listed(b) for b in ("2604001", "2604002", "2604003", "2604004")]
    listed += [_listed("2604005", flag=""), _listed("2604006", count=0)]  # 비공개 · 참가 없음
    calls = []

    def detail(session, bid, deg):
        calls.append(bid)
        return _ok_detail()

    out, _ = _run(monkeypatch, capsys, _FakeDB(store), listed, detail)
    assert calls == ["2604003", "2604004", "2604002"]                # 새것 먼저 · 오류는 맨 뒤
    assert "공개 · 참가 있음 4건 · 이번에 받을 것 3건(새 2 · 다시 1)" in out
    assert "공종별 1순위 있는 건 {'통신': 4}" in out


def test_main_stops_after_consecutive_failures(monkeypatch, capsys):
    calls = []

    def detail(session, bid, deg):
        calls.append(bid)
        raise ConnectionError("전자조달 응답 없음")

    listed = [_listed(f"26040{i:02d}") for i in range(9)]
    db = _FakeDB()
    out, _ = _run(monkeypatch, capsys, db, listed, detail)
    assert len(calls) == M.CONSEC_FAIL_STOP
    assert f"연속 {M.CONSEC_FAIL_STOP}건 실패" in out
    assert "::warning::LH 개찰결과를 한 건도 읽지 못했습니다" in out
    assert all(v["status"] == "error" for v in db.store.values())   # 다음 실행이 다시 받는다


def test_backfill_env_widens_window(monkeypatch, capsys):
    monkeypatch.setenv("LH_OPEN_BACKFILL", "1")
    _, seen = _run(monkeypatch, capsys, _FakeDB(), [], lambda *a, **k: _ok_detail())
    d1, d2 = seen["range"]
    from datetime import datetime
    span = datetime.strptime(d2, "%Y/%m/%d") - datetime.strptime(d1, "%Y/%m/%d")
    assert span == timedelta(days=M.BACKFILL["DAYS"])
    monkeypatch.setenv("LH_OPEN_BACKFILL", "0")
    _, seen = _run(monkeypatch, capsys, _FakeDB(), [], lambda *a, **k: _ok_detail())
    d1, d2 = seen["range"]
    span = datetime.strptime(d2, "%Y/%m/%d") - datetime.strptime(d1, "%Y/%m/%d")
    assert span == timedelta(days=M.DAYS)


def test_main_retries_errors_last_and_not_too_often(monkeypatch, capsys):
    """깨진 옛 줄이 새 결과를 막지 않게 — 새것 먼저, 오류는 20시간이 지난 것만 맨 뒤에(타스 10차)."""
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    store = {("2604001", "00"): {**M.to_row(_listed("2604001"), {"status": "error"}),
                                 "fetched_at": now - timedelta(hours=2)},
             ("2604002", "00"): {**M.to_row(_listed("2604002"), {"status": "error"}),
                                 "fetched_at": now - timedelta(hours=30)}}
    listed = [_listed(b) for b in ("2604001", "2604002", "2604009")]
    calls = []

    def detail(session, bid, deg):
        calls.append(bid)
        return _ok_detail()

    out, _ = _run(monkeypatch, capsys, _FakeDB(store), listed, detail)
    assert calls == ["2604009", "2604002"]
    assert "이번에 받을 것 2건(새 1 · 다시 1)" in out
