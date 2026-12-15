"""LH 입찰공고문에서 낙찰하한율 읽기 (2026-12-15).

LH 는 공고마다 자체 기준(용역적격심사기준 한시적 운영방안 등)으로 낙찰하한율을 정하고,
그 값을 입찰공고문 본문에 적는다 — 「낙찰하한율(88.745%)미만 입찰자는 적격심사 대상에서
제외」. 공공데이터포털 API(입찰공고정보_GW)와 전자조달 상세 화면에는 이 값이 없다.
2026-12-15 공고문 20건 실측: 84.995 · 87.495 · 88.745 · 89.745% — 같은 공종·비슷한
금액에서도 갈려 나라장터 기록으로 짐작할 수 없다.

경로 (LH 전자조달 ebid.lh.or.kr, 로그인 없음):
  1) 목록  BidMasterListCmd.dev?s_bidNum=<공고번호>  → (공고번호, 차수, 업무구분 코드)
  2) 상세  <업무별 상세>.dev 에 POST                 → 첨부 파일 목록
  3) 받기  ebid.framework.download.dev 에 POST       → 입찰공고문(HWP · HWPX)
  4) 본문 글자를 뽑아 「낙찰하한율 … NN.NNN%」를 모두 찾는다 — 값이 하나로 모일 때만 쓴다.

상태: ok(하한율 하나) · none(문구 없음) · ambiguous(여러 값) · nofile(공고문 첨부 없음) ·
unreadable(본문 못 읽음) · notfound(목록에 없음) — 앞의 다섯은 차수가 그대로면 굳는다.
화면이 예상과 다르면(차단 · 점검 안내 · 빈 상세 · 공고문 대신 다른 응답) 예외 → 'error'.

네트워크가 필요한 것은 fetch_* 뿐이고 나머지는 순수 함수(시험 대상)다.
"""
from __future__ import annotations

import io
import re
import struct
import time
import zipfile
import zlib
from typing import Callable

BASE = "https://ebid.lh.or.kr/"
LIST_PATH = "ebid.et.tp.cmd.BidMasterListCmd.dev"
DOWNLOAD_PATH = "ebid.framework.download.dev"
# 업무구분 코드 → 상세 화면 (공사 10 · 용역 20 · 물품 30 · 지급자재 40)
DETAIL_PATHS = {
    "10": "ebid.et.tp.cmd.BidConstructDetailListCmd.dev",
    "20": "ebid.et.tp.cmd.BidsrvcsDetailListCmd.dev",
    "30": "ebid.et.tp.cmd.BidgdsDetailListCmd.dev",
    "40": "ebid.et.tp.cmd.BidctrctgdsDetailListCmd.dev",
}
HEADERS = {"User-Agent": "Mozilla/5.0"}
# 정상 하한율 범위(%) — 적격심사 하한율은 이 안에 든다
RATE_RANGE = (70.0, 100.0)
# 본문 읽기 방식의 판 — 읽는 법을 고치면 올린다. 판이 다른 캐시 줄은 공고문을 다시 읽는다.
PARSER_VERSION = 2  # 2: 공사 공고문의 A금액 · 낙찰제외기준금액 · 98% 기준도 읽음 (2026-12-15)
# 결과가 굳는 상태(차수가 그대로면 다시 받지 않는다). 그 밖(error 등)은 다시 시도한다.
FINAL_STATUSES = ("ok", "none", "ambiguous", "nofile", "unreadable")
# 추천에 쓰는 값의 유효 시간 — 마지막으로 확인한 지 이만큼 지난 'ok' 값은 추천 엔진이 쓰지 않는다
# (전자조달에 며칠 못 들어가면 정정공고로 바뀐 하한율을 못 본 채 옛 값이 남는다).
# 추천은 평일에만 돌아 금요일 저녁 → 월요일 저녁 확인이 72시간 남짓이라 하루를 더 둔다.
FRESH_HOURS = 96

# 캐시 표 — 수집기의 공고 표(bid_announcements)는 수집 때마다 덮어써지므로 따로 둔다.
DDL = """
CREATE TABLE IF NOT EXISTS lh_notice_lower (
    bid_no      TEXT PRIMARY KEY,
    bid_degree  TEXT,
    job_code    TEXT,
    lower_rate  NUMERIC(8,4),
    status      TEXT NOT NULL,
    file_name   TEXT,
    note        TEXT,
    parser_ver  INTEGER,
    tries       INTEGER NOT NULL DEFAULT 0,
    checked_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE lh_notice_lower ADD COLUMN IF NOT EXISTS a_amount BIGINT;
ALTER TABLE lh_notice_lower ADD COLUMN IF NOT EXISTS excl_base BIGINT;
ALTER TABLE lh_notice_lower ADD COLUMN IF NOT EXISTS rule98_eok INTEGER;
"""


class NoticeFetchError(Exception):
    """목록에서 차수를 확인한 뒤의 실패 — 부르는 쪽이 차수가 바뀌었는지 알 수 있게 싣는다."""

    def __init__(self, degree: str, code: str, cause: Exception):
        super().__init__(f"{type(cause).__name__}: {cause}")
        self.degree, self.code, self.cause = degree, code, cause

# ── 본문에서 하한율 찾기 ───────────────────────────────────────────────────
# 실제 문형: 「낙찰하한율(87.495%)미만」 · 「낙찰하한율(예정가격대비 87.495%) 이상」 ·
# 「낙 찰하한율(89.745%)」(줄바꿈 자리) · 「낙찰 하한율(84.995%)」 ·
# 「낙찰하한율이 예정가격 대비 88.745% 미만인」 · 「추정가격별 낙찰하한율(본 용역의 경우 88.745%)」
# 「율」과 숫자 사이에는 숫자가 아닌 글자 25자까지만 — 다른 숫자를 건너뛰지 않게.
_RATE_RE = re.compile(r"낙\s*찰\s*하\s*한\s*율[^0-9%]{0,25}?(\d{2,3}\.\d{1,3})\s*%")


def extract_lower_rates(text: str) -> list[float]:
    """본문의 「낙찰하한율 … NN.NNN%」 값을 나온 순서대로 (정상 범위만)."""
    lo, hi = RATE_RANGE
    out = []
    for m in _RATE_RE.finditer(text or ""):
        v = float(m.group(1))
        if lo <= v < hi:
            out.append(v)
    return out


# 「하한」 뒤 NEAR_CHARS 자 안에 다른 백분율이 있으면 금액 구간별 하한율 표일 수 있다
# (예: 「낙찰하한율 87.745%(10억 미만) · 86.745%(10억 이상)」 — 위 문형에는 앞 값만 걸린다).
# 실제 공고문 9건(2026-12-15)은 문서 전체에서 70~100% 소수 값이 하한율 하나뿐이었다.
_NEAR_RE = re.compile(r"하\s*한")
_PCT_RE = re.compile(r"(\d{2,3}\.\d{1,3})\s*%")
NEAR_CHARS = 120


def nearby_rates(text: str) -> list[float]:
    """「하한」 낱말 뒤 NEAR_CHARS 자 안의 NN.NNN% 값들 (정상 범위만)."""
    lo, hi = RATE_RANGE
    text = text or ""
    out = []
    for m in _NEAR_RE.finditer(text):
        for p in _PCT_RE.finditer(text, m.end(), m.end() + NEAR_CHARS):
            v = float(p.group(1))
            if lo <= v < hi:
                out.append(v)
    return out


def decide(rates: list[float], nearby: list[float] | None = None
           ) -> tuple[str, float | None, str]:
    """찾은 값들 → (상태, 하한율, 메모). 값이 하나로 모일 때만 'ok'.
    nearby — 「하한」 근처의 다른 백분율(nearby_rates). 문형 값과 다른 값이 있으면 'ambiguous'."""
    uniq = sorted({round(v, 4) for v in rates})
    if not uniq:
        return "none", None, "본문에 낙찰하한율 문구 없음"
    allv = sorted(set(uniq) | {round(v, 4) for v in (nearby or ())})
    if len(allv) > 1:
        return "ambiguous", None, "여러 값: " + ", ".join(f"{v:g}" for v in allv)
    return "ok", uniq[0], f"{len(rates)}곳 일치"


# ── 공사 공고문의 A금액 · 낙찰제외기준금액 · 98% 기준 (2026-12-15) ─────────────
# 실제 하한선은 낙찰하한율선(A금액 + (예정가격 − A금액) × 하한율)과 98% 선(예정가격 100억원
# 미만이면 낙찰제외기준금액 × 사정률 × 98%) 중 높은 쪽이다 — 둘 다 공고문에 금액이 적혀 있다.
# 실제 문형(2026-12-15 공고문 29건):
#   「※ 낙찰제외기준금액 : 7,557,035,595원(기초금액 중 …)」 · 「* 낙찰제외기준금액: 1,230,862,003원 (…)」 ·
#   「낙찰제외기준금액 : 기초금액 중 … 합산한 금액(6,081,102,000원)」
#   「※ A금액(가격점수제외금액) : 562,594,486원(…)」 · 「※ A(가격심사제외)금액: 35,163,783원 […]」 ·
#   「A금액(가격심사제외 금액) : 국민연금, … 의 합산액(443,511,797원)」 · 「… 합산액457,178,738(원)」
#   「예정가격이 100억원 미만인 경우에는 … 98% 미만인 경우에는 낙찰자 및 심사대상에서 제외」
# 이름표 뒤 일정 글자 안의 첫 금액만 본다 — 금액이 안 적힌 공고(정의만 있음)는 None.
# 「낙찰제외기준금액 : N원」 · 「낙찰제외기준금액(N원)에 대하여」(2604518) 두 꼴
_XBASE_LABEL = re.compile(r"낙\s*찰\s*제\s*외\s*기\s*준\s*금\s*액\s*\*?\s*"
                          r"(?:[:：]|\(\s*(?=[\d,]{6,}\s*원))")
_A_LABEL = re.compile(
    r"A\s*(?:금\s*액)?\s*\(\s*가\s*격\s*(?:점\s*수|심\s*사)\s*제\s*외\s*(?:금\s*액)?\s*\)"
    r"\s*(?:금\s*액)?\s*\*?\s*[:：]")
_WON_RE = re.compile(r"([\d,]{5,})\s*\(?\s*원")
_RULE98_RE = re.compile(r"예\s*정\s*가\s*격\s*이\s*(\d{2,4})\s*억\s*원\s*미\s*만")
_PCT98_RE = re.compile(r"98\s*%\s*미\s*만")


def _amount_after(label: re.Pattern, text: str, window: int, min_digits: int
                  ) -> tuple[int | None, str]:
    """이름표 뒤 window 글자(다음 이름표가 나오면 거기까지) 안의 금액 — 한 이름표 뒤에 서로 다른
    금액이 둘 이상이면(항목별 금액 · 기초금액이 먼저 나오는 꼴) 어느 것이 그 값인지 못 가리므로
    「여러 금액」으로 보류한다(2026-12-15 타스 10차 · 그날 공사 공고문 19건은 모두 금액 하나)."""
    vals, crowded = [], False
    for m in label.finditer(text):
        seg = text[m.end(): m.end() + window]
        nxt = [n.start() for n in (_A_LABEL.search(seg), _XBASE_LABEL.search(seg)) if n]
        if nxt:
            seg = seg[:min(nxt)]
        amts = {int(a.group(1).replace(",", "")) for a in _WON_RE.finditer(seg)
                if len(a.group(1).replace(",", "")) >= min_digits}
        if len(amts) > 1:
            crowded = True
        elif amts:
            vals.append(amts.pop())
    if crowded:
        return None, "여러 금액"
    uniq = sorted(set(vals))
    if not uniq:
        return None, "없음"
    if len(uniq) > 1:
        return None, "여러 값"
    return uniq[0], "ok"


def extract_cost_terms(text: str) -> dict:
    """공고문 → {'a_amount', 'excl_base', 'rule98_eok', 'cost_note'}.
    rule98_eok: 98% 기준이 걸리는 예정가격 상한(억원) · 0 = 98% 문구는 있는데 상한을 못 가림
    (엔진은 늘 적용으로 본다) · None = 98% 기준 없음."""
    t = re.sub(r"\s+", " ", text or "")
    x, xn = _amount_after(_XBASE_LABEL, t, 200, 6)
    a, an = _amount_after(_A_LABEL, t, 260, 5)
    rule = None
    if _PCT98_RE.search(t) and "낙찰제외기준금액" in t.replace(" ", ""):
        eoks = sorted({int(m.group(1)) for m in _RULE98_RE.finditer(t)})
        rule = eoks[0] if len(eoks) == 1 else 0
    return {"a_amount": a, "excl_base": x, "rule98_eok": rule,
            "cost_note": f"A금액 {an} · 낙찰제외기준금액 {xn} · 98% 기준 "
                         + ("없음" if rule is None else f"{rule}억 미만" if rule else "상한 불명")}


# ── 전자조달 화면 읽기 ─────────────────────────────────────────────────────
_ROW_RE = re.compile(r"fn_dds_open\(\s*'(\d+)'\s*,\s*'(\d+)'\s*,\s*'(\d+)'")
_ATT_RE = re.compile(
    r"'([^'<>]*?_\d{14,20}\.[A-Za-z0-9]{2,5})'\s*,\s*'/attachEBID/bidinfo/[^']*'\s*,\s*'([^']*)'")


def parse_list_rows(html: str, bid_no: str) -> list[tuple[str, str, str]]:
    """목록 화면 → 그 공고번호의 (공고번호, 차수, 업무구분 코드)들."""
    return [r for r in _ROW_RE.findall(html or "") if r[0] == bid_no]


def latest_row(rows: list[tuple[str, str, str]]) -> tuple[str, str, str] | None:
    """차수가 가장 큰 줄 (정정·재공고가 있으면 그것이 지금 공고)."""
    return max(rows, key=lambda r: int(r[1])) if rows else None


def parse_attachments(html: str) -> list[tuple[str, str]]:
    """상세 화면 → (서버 파일명, 원래 파일명) 목록."""
    seen, out = set(), []
    for server, orig in _ATT_RE.findall(html or ""):
        if server not in seen:
            seen.add(server)
            out.append((server, orig))
    return out


_NOTICE_EXT = (".hwp", ".hwpx")
_NOT_NOTICE = ("양식", "서식")
_ATTACHED = "공고첨부"  # 「(공고첨부) 과업내용서」 — 공고문에 딸린 첨부이지 공고문이 아니다


def is_correction_notice(name: str) -> bool:
    """정정 · 변경공고문 이름인가 — 「(정정공고)입찰공고문」 · 「입찰공고문(정정)」 · 「변경공고」.
    「…안내서_정정.hwpx」처럼 공고문이 아닌 정정 첨부는 아니다. 「변경」은 공사 이름
    (「용도변경 공사」)에도 들어가므로 「변경공고」로 붙어 있을 때만 본다."""
    n = name.replace(" ", "").replace(_ATTACHED, "")
    return "정정공고" in n or "변경공고" in n or ("정정" in n and "공고문" in n)


def notice_candidates(atts: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """입찰공고문 후보(HWP·HWPX · 양식 · 서식 · 공고첨부 제외).
    정정 · 변경공고문이 첨부에 있으면 그것들만, 없으면 이름에 「공고문」이 든 것, 그것도
    없으면 「공고」가 든 것."""
    cands = [a for a in atts
             if a[1].lower().endswith(_NOTICE_EXT) and not any(w in a[1] for w in _NOT_NOTICE)
             and _ATTACHED not in a[1].replace(" ", "")]
    if any(is_correction_notice(a[1]) for a in atts):
        return [a for a in cands if is_correction_notice(a[1])]
    for key in ("공고문", "공고"):
        hit = [a for a in cands if key in a[1].replace(" ", "")]
        if hit:
            return hit
    return []


def pick_notice(atts: list[tuple[str, str]]) -> tuple[str, str] | None:
    """첨부 중 읽을 입찰공고문 하나 — 후보(notice_candidates)가 꼭 하나일 때만.
    정정 · 변경공고문이 PDF 등으로만 있으면 남아 있는 옛 공고문을 읽지 않고, 후보가 둘 이상이면
    어느 것이 지금 공고문인지 모르므로 고르지 않는다(추천하지 않는 쪽)."""
    hit = notice_candidates(atts)
    return hit[0] if len(hit) == 1 else None


# ── HWP(5.0) · HWPX 본문 글자 ────────────────────────────────────────────
_END = 0xFFFFFFFA  # 이 값 이상은 사슬 끝·빈 칸 표시


def _ole_streams(data: bytes) -> dict[str, bytes]:
    """OLE 복합 문서(HWP 5.0 의 겉) → {경로: 내용}. 읽기 전용 최소 구현."""
    if data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ValueError("OLE 문서가 아님")
    ss = 1 << struct.unpack_from("<H", data, 30)[0]
    mss = 1 << struct.unpack_from("<H", data, 32)[0]
    first_dir = struct.unpack_from("<I", data, 48)[0]
    cutoff = struct.unpack_from("<I", data, 56)[0]
    first_mfat = struct.unpack_from("<I", data, 60)[0]
    first_difat, n_difat = struct.unpack_from("<II", data, 68)

    def sec(i: int) -> bytes:
        return data[(i + 1) * ss:(i + 2) * ss]

    per = ss // 4
    difat = list(struct.unpack_from("<109I", data, 76))
    d = first_difat
    for _ in range(n_difat):
        if d >= _END:
            break
        vals = struct.unpack("<%dI" % per, sec(d))
        difat += vals[:-1]
        d = vals[-1]
    fat: list[int] = []
    for s in difat:
        if s < _END:
            fat += struct.unpack("<%dI" % per, sec(s))

    def chain(start: int, table: list[int]) -> list[int]:
        out, seen = [], set()
        while start < _END and start not in seen and start < len(table):
            seen.add(start)
            out.append(start)
            start = table[start]
        return out

    dirdata = b"".join(sec(i) for i in chain(first_dir, fat))
    entries = []
    for off in range(0, len(dirdata) - 127, 128):
        e = dirdata[off:off + 128]
        nl = struct.unpack_from("<H", e, 64)[0]
        entries.append({
            "name": e[:max(nl - 2, 0)].decode("utf-16-le", "ignore"),
            "type": e[66],
            "left": struct.unpack_from("<i", e, 68)[0],
            "right": struct.unpack_from("<i", e, 72)[0],
            "child": struct.unpack_from("<i", e, 76)[0],
            "start": struct.unpack_from("<I", e, 116)[0],
            "size": struct.unpack_from("<I", e, 120)[0],
        })
    if not entries:
        raise ValueError("디렉터리 없음")
    root = entries[0]
    ministream = b"".join(sec(i) for i in chain(root["start"], fat))
    mfat: list[int] = []
    for s in chain(first_mfat, fat):
        mfat += struct.unpack("<%dI" % per, sec(s))

    def read(e: dict) -> bytes:
        if e["size"] < cutoff:
            return b"".join(ministream[i * mss:(i + 1) * mss]
                            for i in chain(e["start"], mfat))[:e["size"]]
        return b"".join(sec(i) for i in chain(e["start"], fat))[:e["size"]]

    out: dict[str, bytes] = {}
    seen: set[int] = set()

    def walk(idx: int, prefix: str) -> None:
        if idx < 0 or idx >= len(entries) or idx in seen:
            return
        seen.add(idx)
        e = entries[idx]
        walk(e["left"], prefix)
        walk(e["right"], prefix)
        path = prefix + e["name"]
        if e["type"] == 2:
            out[path] = read(e)
        elif e["type"] == 1:
            walk(e["child"], path + "/")

    walk(root["child"], "")
    return out


# 문단 글자(HWPTAG_PARA_TEXT = 67) 안의 제어 문자 — 이것들은 8글자(16바이트)를 차지한다
_EXT_CTRL = set(range(1, 10)) | {11, 12} | set(range(14, 24))
_PARA_TEXT = 67


def _para_texts(raw: bytes) -> list[str]:
    i, out = 0, []
    while i + 4 <= len(raw):
        h = struct.unpack_from("<I", raw, i)[0]
        i += 4
        tag, size = h & 0x3FF, (h >> 20) & 0xFFF
        if size == 0xFFF:
            size = struct.unpack_from("<I", raw, i)[0]
            i += 4
        body = raw[i:i + size]
        i += size
        if tag != _PARA_TEXT:
            continue
        chars, j = [], 0
        while j + 2 <= len(body):
            c = struct.unpack_from("<H", body, j)[0]
            if c in _EXT_CTRL:
                if c == 9:
                    chars.append("\t")
                j += 16
                continue
            j += 2
            if c in (10, 13):
                chars.append(" ")
            elif c >= 32:
                chars.append(chr(c))
        t = "".join(chars).strip()
        if t:
            out.append(t)
    return out


def hwp_text(data: bytes) -> str:
    """HWP 5.0 본문 글자. 배포용(암호화) 문서는 ValueError."""
    st = _ole_streams(data)
    if "FileHeader" not in st:
        raise ValueError("HWP 머리 없음")
    flags = struct.unpack_from("<I", st["FileHeader"], 36)[0]
    if flags & 0b110:  # 암호 · 배포용
        raise ValueError("암호·배포용 문서")
    parts = []
    for name in sorted(k for k in st if k.startswith("BodyText/")):
        raw = st[name]
        if flags & 1:
            raw = zlib.decompress(raw, -15)
        parts += _para_texts(raw)
    return "\n".join(parts)


def hwpx_text(data: bytes) -> str:
    """HWPX(압축 XML) 본문 글자 — 문단 끝만 띄우고 나머지 표지는 붙여 지운다
    (한 문단 안의 숫자가 표지 자리에서 끊기지 않게)."""
    z = zipfile.ZipFile(io.BytesIO(data))
    parts = []
    for n in sorted(x for x in z.namelist() if re.match(r"Contents/section\d+\.xml$", x)):
        x = z.read(n).decode("utf-8", "replace")
        x = re.sub(r"</hp:p>", "\n", x)
        parts.append(re.sub(r"<[^>]+>", "", x))
    return "\n".join(parts)


def document_text(data: bytes) -> str:
    if data[:4] == b"\xd0\xcf\x11\xe0":
        return hwp_text(data)
    if data[:2] == b"PK":
        return hwpx_text(data)
    raise ValueError("HWP·HWPX 가 아님")


# ── 네트워크 ──────────────────────────────────────────────────────────────
def _post(session, path: str, params: dict, referer: str, timeout: int = 30,
          sleep: Callable[[float], None] = time.sleep, retries: int = 1):
    url = BASE + path
    last = None
    for attempt in range(retries + 1):
        try:
            r = session.post(url, data=params, timeout=timeout,
                             headers={**HEADERS, "Referer": referer})
            r.raise_for_status()
            return r
        except Exception as e:  # 연결 끊김·시간 초과 — 한 번만 다시
            last = e
            if attempt < retries:
                sleep(3)
    raise last


def _result(degree, code, status, rate=None, file_name=None, note=None,
            terms: dict | None = None) -> dict:
    terms = terms or {}
    return {"bid_degree": degree, "job_code": code, "status": status, "lower_rate": rate,
            "file_name": file_name, "note": note, "parser_ver": PARSER_VERSION,
            "a_amount": terms.get("a_amount"), "excl_base": terms.get("excl_base"),
            "rule98_eok": terms.get("rule98_eok")}


def fetch_notice_lower(session, bid_no: str, prev: dict | None = None,
                       pause: float = 1.0,
                       sleep: Callable[[float], None] = time.sleep) -> dict:
    """공고번호 → {'bid_degree','job_code','status','lower_rate','file_name','note','parser_ver',
    'a_amount','excl_base','rule98_eok'}.

    prev 가 결과가 굳은 상태이고 차수·읽기 판이 그대로면 공고문을 다시 받지 않고
    prev 값을 돌려준다(목록 한 번만 본다).
    화면이 예상과 다르면(차단·점검 안내·빈 상세·공고문 대신 다른 응답) 예외를 낸다 —
    부르는 쪽이 'error' 로 적고 다음 실행에 다시 본다. 목록에서 차수를 확인한 뒤의
    실패는 NoticeFetchError(차수 실음)."""
    list_url = BASE + LIST_PATH
    r = _post(session, LIST_PATH, {"s_bidNum": bid_no}, list_url, sleep=sleep)
    if "BidMasterListCmd" not in r.text:
        raise RuntimeError(f"전자조달 목록 화면이 아님 (응답 {len(r.content)}바이트)")
    row = latest_row(parse_list_rows(r.text, bid_no))
    if not row:
        return _result(None, None, "notfound", note="전자조달 목록에 없음")
    _, degree, code = row
    if (prev and prev.get("bid_degree") == degree and prev.get("status") in FINAL_STATUSES
            and prev.get("parser_ver") == PARSER_VERSION):
        return _result(degree, code, prev["status"], prev.get("lower_rate"),
                       prev.get("file_name"), prev.get("note"), terms=prev)
    path = DETAIL_PATHS.get(code)
    if not path:
        return _result(degree, code, "nofile", note=f"모르는 업무구분 코드 {code}")
    try:
        sleep(pause)
        r = _post(session, path, {"bidNum": bid_no, "bidDegree": degree, "cstrtnJobGbCd": code,
                                  "emrgncyOrder": "N"}, list_url, sleep=sleep)
        atts = parse_attachments(r.text)
        if not atts:  # LH 공고에는 첨부가 늘 있다 — 0건이면 화면이 비정상
            raise RuntimeError(f"상세 화면에 첨부 목록 없음 (응답 {len(r.content)}바이트)")
        att = pick_notice(atts)
        if not att:
            n = len(notice_candidates(atts))
            why = ("정정·변경공고문을 고를 수 없음(HWP·HWPX 아님 또는 여럿)"
                   if any(is_correction_notice(a[1]) for a in atts)
                   else f"공고문 후보 {n}개 — 하나로 정할 수 없음" if n > 1
                   else "입찰공고문(HWP·HWPX) 첨부 없음")
            return _result(degree, code, "nofile",
                           note=why + ": " + ", ".join(a[1] for a in atts)[:200])
        server, orig = att
        sleep(pause)
        r = _post(session, DOWNLOAD_PATH, {"download.filespec": "bidinfo",
                                           "download.filename": orig.replace(" ", ""),
                                           "download.savedname": server, "download.bidnum": ""},
                  BASE + path, timeout=60, sleep=sleep)
        data = r.content
        if data[:4] != b"\xd0\xcf\x11\xe0" and data[:2] != b"PK":
            raise RuntimeError(f"공고문 대신 다른 응답 ({r.headers.get('Content-Type')}, "
                               f"{len(data)}바이트)")
    except Exception as e:
        raise NoticeFetchError(degree, code, e) from e
    try:
        text = document_text(data)
    except Exception as e:
        return _result(degree, code, "unreadable", file_name=orig,
                       note=f"본문 읽기 실패: {type(e).__name__} {str(e)[:80]}")
    status, rate, note = decide(extract_lower_rates(text), nearby_rates(text))
    terms = extract_cost_terms(text)
    return _result(degree, code, status, rate, orig, f"{note} · {terms['cost_note']}", terms=terms)
