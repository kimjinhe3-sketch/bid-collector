"""LH 공고문 하한율 캐시(scripts/lh_notice_lower.py, 2026-12-15) — DB · 네트워크 없이."""
from datetime import datetime, timedelta, timezone

import pytest

from collectors import lh_notice as L
from scripts import lh_notice_lower as M

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _row(status="ok", hours=1, tries=0, ver=L.PARSER_VERSION, degree="00", rate=88.745):
    return {"bid_no": "2604525", "bid_degree": degree, "job_code": "20", "status": status,
            "lower_rate": rate, "file_name": "공고문.hwp", "note": "", "parser_ver": ver,
            "tries": tries, "checked_at": NOW - timedelta(hours=hours)}


def test_needs_check():
    assert M.needs_check(None, NOW)
    assert not M.needs_check(_row(hours=1), NOW)
    assert M.needs_check(_row(hours=M.RECHECK_HOURS), NOW)
    assert M.needs_check(_row(hours=1, ver=L.PARSER_VERSION - 1), NOW)   # 읽는 법이 바뀜
    assert M.needs_check(_row(hours=1, ver=None), NOW)
    for st in ("none", "ambiguous", "nofile", "unreadable", "notfound"):
        assert not M.needs_check(_row(status=st, hours=1), NOW)
    assert M.needs_check(_row(status="error", hours=0, tries=M.MAX_TRIES - 1, ver=None), NOW)
    assert not M.needs_check(_row(status="error", hours=1, tries=M.MAX_TRIES, ver=None), NOW)
    assert M.needs_check(_row(status="error", hours=M.RECHECK_HOURS, tries=M.MAX_TRIES,
                              ver=None), NOW)


def _ok(bid, prev):
    return {"bid_degree": "01", "job_code": "20", "status": "ok", "lower_rate": 87.495,
            "file_name": "(정정공고)입찰공고문.hwpx", "note": "1곳 일치",
            "parser_ver": L.PARSER_VERSION}


def _raise(exc):
    def f(bid, prev):
        raise exc
    return f


def test_process_success_resets_tries():
    row, key = M.process("2604254", _row(status="error", tries=3, ver=None), _ok)
    assert key == "ok" and row["bid_no"] == "2604254" and row["tries"] == 0
    assert row["lower_rate"] == 87.495 and row["parser_ver"] == L.PARSER_VERSION
    assert set(row) == {"bid_no", "bid_degree", "job_code", "lower_rate", "status",
                        "file_name", "note", "parser_ver", "tries",
                        "a_amount", "excl_base", "rule98_eok"}


def test_process_keeps_previous_value_on_failure_before_degree_known():
    row, key = M.process("2604525", _row(), _raise(ConnectionError("끊김")))
    assert (row, key) == (None, "error")                       # 캐시는 그대로


def test_process_keeps_previous_value_when_degree_unchanged():
    err = L.NoticeFetchError("00", "20", RuntimeError("공고문 대신 다른 응답"))
    row, key = M.process("2604525", _row(degree="00", ver=L.PARSER_VERSION - 1), _raise(err))
    assert (row, key) == (None, "error")


def test_process_drops_old_value_when_degree_changed():
    """정정공고로 차수가 바뀐 뒤 새 공고문을 못 읽으면 옛 하한율을 쓰지 않는다."""
    err = L.NoticeFetchError("01", "20", RuntimeError("상세 화면에 첨부 목록 없음"))
    row, key = M.process("2604525", _row(degree="00"), _raise(err))
    assert key == "error"
    assert row["status"] == "error" and row["lower_rate"] is None
    assert row["bid_degree"] == "01" and row["tries"] == 1 and row["parser_ver"] is None
    assert "NoticeFetchError" in row["note"]


@pytest.mark.parametrize("prev, tries", [
    (None, 1),
    (_row(status="error", tries=2, ver=None, rate=None), 3),
])
def test_process_counts_consecutive_errors(prev, tries):
    row, key = M.process("2604525", prev, _raise(TimeoutError("시간 초과")))
    assert key == "error" and row["status"] == "error" and row["tries"] == tries
    assert row["lower_rate"] is None and row["note"].startswith("TimeoutError")


def test_upsert_sql_covers_every_row_key():
    row, _ = M.process("2604525", None, _ok)
    for k in row:
        assert f"%({k})s" in M.UPSERT_SQL
    err, _ = M.process("2604525", None, _raise(ValueError("x")))
    for k in err:
        assert f"%({k})s" in M.UPSERT_SQL


class _Cur:
    def __init__(self, rows):
        self.rows, self.sql, self.params = rows, None, None

    def execute(self, sql, params=None):
        self.sql, self.params = sql, params

    def fetchall(self):
        return self.rows


def test_load_targets_matches_engine_gate():
    cur = _Cur([{"bid_no": "2604425"}, {"bid_no": "2604525"}])
    assert M.load_targets(cur) == ["2604425", "2604525"]
    assert "source = 'lh_api'" in cur.sql and "LIKE '%%적격%%'" in cur.sql
    assert "ORDER BY close_date" in cur.sql
    assert sorted(cur.params[0]) == ["공사", "물품", "용역"]


# ── 한 실행 전체 (가짜 DB) ─────────────────────────────────────────────────
class _FakeDB:
    def __init__(self, targets, store=None):
        self.targets, self.store = targets, store or {}

    def cursor(self):
        db = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                s = " ".join(sql.split())
                self.rows = []
                if s.startswith("CREATE TABLE"):
                    return
                if s.startswith("SELECT bid_no FROM bid_announcements"):
                    self.rows = [{"bid_no": b} for b in db.targets]
                elif s.startswith("SELECT * FROM lh_notice_lower"):
                    self.rows = [dict(db.store[b]) for b in params[0] if b in db.store]
                elif s.startswith("INSERT INTO lh_notice_lower"):
                    db.store[params["bid_no"]] = {**params, "checked_at": datetime.now(timezone.utc)}
                elif s.startswith("SELECT status, COUNT(*)"):
                    c = {}
                    for b in params[0]:
                        if b in db.store:
                            c[db.store[b]["status"]] = c.get(db.store[b]["status"], 0) + 1
                    self.rows = [{"status": k, "n": v} for k, v in sorted(c.items())]
                elif s.startswith("SELECT lower_rate, COUNT(*)"):
                    self.rows = []
                elif s.startswith("SELECT COUNT(*) AS n FROM lh_notice_lower"):
                    assert "status = 'ok'" in s and "checked_at < NOW() - (%s * INTERVAL '1 hour')" in s
                    bids, hours = params
                    cut = datetime.now(timezone.utc) - timedelta(hours=hours)
                    self.rows = [{"n": sum(1 for b in bids if b in db.store
                                           and db.store[b]["status"] == "ok"
                                           and db.store[b]["checked_at"] < cut)}]
                else:
                    raise AssertionError(s[:80])

            def fetchall(self):
                return self.rows

        return Cur()

    def commit(self):
        pass

    def close(self):
        pass


def _run(monkeypatch, capsys, db, fetch):
    monkeypatch.setattr(M, "_conn", lambda: db)
    monkeypatch.setattr(M, "PAUSE", 0)
    monkeypatch.setattr(L, "fetch_notice_lower", fetch)
    assert M.main() == 0
    return capsys.readouterr().out


def test_main_stops_after_consecutive_failures(monkeypatch, capsys):
    calls = []

    def fetch(session, bid, prev, pause=0):
        calls.append(bid)
        raise ConnectionError("전자조달 응답 없음")

    db = _FakeDB([f"26000{i:02d}" for i in range(12)])
    out = _run(monkeypatch, capsys, db, fetch)
    assert len(calls) == M.CONSEC_FAIL_STOP                    # 남은 7건은 두드리지 않음
    assert f"연속 {M.CONSEC_FAIL_STOP}건 실패" in out and "7건은 다음 실행에" in out
    assert "::warning::LH 공고문을 한 건도 읽지 못했습니다" in out


def test_main_failures_not_in_a_row_do_not_stop(monkeypatch, capsys):
    calls = []

    def fetch(session, bid, prev, pause=0):
        calls.append(bid)
        if len(calls) % 3 == 0:
            return {"bid_degree": "00", "job_code": "20", "status": "ok", "lower_rate": 88.745,
                    "file_name": "f.hwp", "note": "1곳 일치", "parser_ver": L.PARSER_VERSION}
        raise ConnectionError("간헐 끊김")

    db = _FakeDB([f"26000{i:02d}" for i in range(9)])
    out = _run(monkeypatch, capsys, db, fetch)
    assert len(calls) == 9 and "연속" not in out


def test_main_warns_when_ok_value_goes_stale(monkeypatch, capsys):
    old = datetime.now(timezone.utc) - timedelta(hours=L.FRESH_HOURS + 1)
    store = {"2604525": {**_row(), "bid_no": "2604525", "checked_at": old}}

    def fetch(session, bid, prev, pause=0):
        raise RuntimeError("전자조달 목록 화면이 아님")         # 차수 확인 전 실패 — 옛 값 유지

    out = _run(monkeypatch, capsys, _FakeDB(["2604525"], store), fetch)
    assert store["2604525"]["status"] == "ok" and store["2604525"]["checked_at"] == old
    assert f"1건이 {L.FRESH_HOURS}시간 넘게 다시 확인되지 않아 추천에서 빠집니다" in out
