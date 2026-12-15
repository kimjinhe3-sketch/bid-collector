"""LH 입찰공고문 낙찰하한율 읽기(collectors/lh_notice.py, 2026-12-15) — 네트워크 없이.

문형은 2026-12-15 실제 LH 공고문에서 옮겼다(공사 · 용역 · 물품). HWP 는 합성한 OLE 문서로,
전자조달 화면은 실제 화면에서 뜬 꼴(목록 줄 · 첨부 줄)로 시험한다.
"""
import io
import struct
import zipfile
import zlib

import pytest

from collectors import lh_notice as L

# ── 합성 HWP(OLE 복합 문서 v3) ──────────────────────────────────────────────
_END, _FREE, _FATSECT = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD


def _cfb(streams: dict) -> bytes:
    """{'BodyText/Section0': bytes, ...} → OLE 복합 문서. 4096 바이트 미만은 미니 스트림에."""
    ss, mss, cut = 512, 64, 4096
    entries = [dict(name="Root Entry", type=5, child=-1, left=-1, right=-1, start=_END, size=0)]
    storages, data_for = {}, {}

    def add(name, typ, parent):
        idx = len(entries)
        entries.append(dict(name=name, type=typ, child=-1, left=-1, right=-1, start=_END, size=0))
        p = entries[parent]
        if p["child"] == -1:
            p["child"] = idx
        else:
            c = p["child"]
            while entries[c]["right"] != -1:
                c = entries[c]["right"]
            entries[c]["right"] = idx
        return idx

    for path, data in streams.items():
        parts = path.split("/")
        parent = 0
        for st in parts[:-1]:
            if (parent, st) not in storages:
                storages[(parent, st)] = add(st, 1, parent)
            parent = storages[(parent, st)]
        data_for[add(parts[-1], 2, parent)] = data

    mini, minifat, big = bytearray(), [], {}
    for idx, data in data_for.items():
        e = entries[idx]
        e["size"] = len(data)
        if len(data) < cut:
            n = max(1, -(-len(data) // mss))
            e["start"] = len(minifat)
            minifat += [len(minifat) + k + 1 for k in range(n - 1)] + [_END]
            mini += data + b"\0" * (n * mss - len(data))
        else:
            big[idx] = data

    fat, sectors = [], []

    def alloc(blob: bytes) -> int:
        n = max(1, -(-len(blob) // ss))
        start = len(fat)
        fat.extend(start + k + 1 for k in range(n - 1))
        fat.append(_END)
        blob = blob + b"\0" * (n * ss - len(blob))
        sectors.extend(blob[k * ss:(k + 1) * ss] for k in range(n))
        return start

    fat.append(_FATSECT)                       # 0번 칸 = FAT 자신
    sectors.append(None)
    dir_start = len(fat)
    dirblob = bytearray()
    for e in entries:  # 칸 번호가 먼저 필요하므로 디렉터리는 자리만 잡고 나중에 채운다
        dirblob += b"\0" * 128
    alloc(bytes(dirblob))
    mfat_start = alloc(b"".join(struct.pack("<I", v) for v in minifat)) if minifat else _END
    if mini:
        entries[0]["start"] = alloc(bytes(mini))
        entries[0]["size"] = len(mini)
    for idx, data in big.items():
        entries[idx]["start"] = alloc(data)
    assert len(fat) <= ss // 4, "시험용 빌더는 FAT 한 칸까지만"

    dirblob = bytearray()
    for e in entries:
        nm = (e["name"] + "\0").encode("utf-16-le")
        ent = bytearray(128)
        ent[:len(nm)] = nm
        struct.pack_into("<H", ent, 64, len(nm))
        ent[66], ent[67] = e["type"], 1
        struct.pack_into("<iii", ent, 68, e["left"], e["right"], e["child"])
        struct.pack_into("<II", ent, 116, e["start"], e["size"])
        dirblob += ent
    dn = -(-len(dirblob) // ss)
    dirblob += b"\0" * (dn * ss - len(dirblob))
    for k in range(dn):
        sectors[dir_start + k] = bytes(dirblob[k * ss:(k + 1) * ss])
    fat += [_FREE] * (ss // 4 - len(fat))
    sectors[0] = struct.pack("<%dI" % (ss // 4), *fat)

    hdr = bytearray(512)
    hdr[:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<HHHHH", hdr, 24, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<II", hdr, 44, 1, dir_start)              # FAT 칸 수 · 첫 디렉터리 칸
    struct.pack_into("<IIIII", hdr, 56, cut, mfat_start, 1 if minifat else 0, _END, 0)
    difat = [0] + [_FREE] * 108
    struct.pack_into("<109I", hdr, 76, *difat)
    return bytes(hdr) + b"".join(sectors)


def _rec(tag: int, payload: bytes) -> bytes:
    size = len(payload)
    if size >= 0xFFF:
        return struct.pack("<II", tag | (0xFFF << 20), size) + payload
    return struct.pack("<I", tag | (size << 20)) + payload


def _para(text: str, ctrl: bool = True) -> bytes:
    """문단 글자 레코드. ctrl=확장 제어 문자(구역 정의, 16바이트)를 앞에 붙인다.
    글 안의 탭은 HWP 처럼 16바이트 제어 문자로 넣는다."""
    b = b""
    if ctrl:
        b += struct.pack("<H", 2) + b"\x07" * 12 + struct.pack("<H", 2)
    for ch in text:
        b += struct.pack("<H", 9) + b"\x00" * 14 if ch == "\t" else ch.encode("utf-16-le")
    return _rec(67, b + struct.pack("<H", 13))


def _hwp(sections: list[bytes], flags: int = 1) -> bytes:
    hdr = bytearray(256)
    hdr[:17] = b"HWP Document File"
    struct.pack_into("<II", hdr, 32, 0x05000300, flags)
    streams = {"FileHeader": bytes(hdr)}
    for i, sec in enumerate(sections):
        if flags & 1:
            c = zlib.compressobj(9, zlib.DEFLATED, -15)
            sec = c.compress(sec) + c.flush()
        streams[f"BodyText/Section{i}"] = sec
    return _cfb(streams)


def _hwpx(xml_sections: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/hwp+zip")
        for i, x in enumerate(xml_sections):
            z.writestr(f"Contents/section{i}.xml", x)
        z.writestr("Contents/header.xml", "<hh:head>낙찰하한율(77.777%)</hh:head>")
    return buf.getvalue()


# ── 본문 문형 ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("sentence, rate", [
    ("낙찰하한율(87.495%)미만 입찰자는 적격심사 대상에서 제외합니다.", 87.495),        # 공사
    ("예정가격이하로서 낙찰하한율(예정가격대비 87.495%) 이상 최저가격으로", 87.495),
    ("종합평점이 95점 이상 인 자를 낙찰자로 결정하며, 낙 찰하한율(89.745%) 미만", 89.745),
    ("85점 이상인 자를 낙찰자로 결정하고, 낙찰 하한율(84.995%) 미만 입찰자는", 84.995),  # 경비
    ("낙찰하한율(예정가격 대비 86.245%)이상 예정가격이하 최저가 입찰자 순으로", 86.245),  # 물품
    ("* 낙찰하한율인 예정가격 대비 87.495% 미만인 입찰업체는 적격심사대상에서 제외", 87.495),
    ("낙찰하한율( 88.745 % )미만", 88.745),
])
def test_extract_real_sentences(sentence, rate):
    assert L.extract_lower_rates(sentence) == [rate]


def test_extract_ignores_out_of_range_far_and_interrupted_numbers():
    assert L.extract_lower_rates("낙찰하한율(60.000%)") == []          # 범위 밖
    assert L.extract_lower_rates("낙찰하한율(100.000%)") == []         # 상한 미포함
    far = "낙찰하한율은 우리공사 기준에 따르며 자세한 사항은 붙임을 참조하시기 바랍니다 88.745%"
    assert L.extract_lower_rates(far) == []                            # 25자 넘게 떨어짐
    assert L.extract_lower_rates("낙찰하한율 2. 계약조건 88.745%") == []  # 사이에 다른 숫자
    assert L.extract_lower_rates("낙찰하한율 미만인 입찰자는 적격심사 대상에서 제외") == []
    assert L.extract_lower_rates("") == [] and L.extract_lower_rates(None) == []


def test_decide():
    assert L.decide([])[0] == "none"
    assert L.decide([88.745, 88.745]) == ("ok", 88.745, "2곳 일치")
    st, rate, note = L.decide([88.745, 87.495])
    assert (st, rate) == ("ambiguous", None) and "87.495" in note and "88.745" in note
    # 「하한」 근처의 다른 값(구간별 하한율 표)이 있으면 하나로 모이지 않은 것
    assert L.decide([87.745], [87.745]) == ("ok", 87.745, "1곳 일치")
    st, rate, note = L.decide([87.745], [87.745, 86.745])
    assert (st, rate) == ("ambiguous", None) and "86.745" in note and "87.745" in note
    assert L.decide([], [87.745])[0] == "none"            # 문형 값이 없으면 근처 값만으로 정하지 않음


def test_nearby_rates_catches_banded_table_but_not_real_clauses():
    banded = "낙찰하한율 87.745%(추정가격 10억원 미만) · 86.745%(10억원 이상)"
    assert L.extract_lower_rates(banded) == [87.745]       # 문형에는 앞 값만 걸린다
    assert L.nearby_rates(banded) == [87.745, 86.745]
    assert L.decide(L.extract_lower_rates(banded), L.nearby_rates(banded))[0] == "ambiguous"
    table = "구분 | 낙찰 하한율 | 비고 10억 미만 | 87.745 % | 10억 이상 | 86.745 %"
    assert L.extract_lower_rates(table) == []              # 사이에 숫자 — 문형에 안 걸림
    assert sorted(L.nearby_rates(table)) == [86.745, 87.745]
    # 실제 공고문 문장(2604524) — 근처에 다른 백분율 없음
    real = ("가. 낙찰자결정은 낙찰하한율(예정가격 대비 82.495%)이상 예정가격이하 최저가 입찰자 순으로 "
            "우리공사 「물품구매(제조)적격심사 심사기준」을 적용․심사하여 종합평점 85점이상인 자를 "
            "낙찰자로 결정합니다. 낙찰하한율 미만인 입찰자는 적격심사 대상에서 제외하며")
    assert L.decide(L.extract_lower_rates(real), L.nearby_rates(real)) == ("ok", 82.495, "1곳 일치")
    far = "낙찰하한율(88.745%) 미만 제외" + "가" * 130 + " 87.000%"
    assert L.nearby_rates(far) == [88.745]                 # 120자 밖은 보지 않는다
    assert L.nearby_rates("") == [] and L.nearby_rates(None) == []


# ── 전자조달 화면 ───────────────────────────────────────────────────────────
LIST_HTML = """
<form name="sform" action="/ebid.et.tp.cmd.BidMasterListCmd.dev"></form>
<script>function fn_dds_open(bidNum, bidDegree, cstrtnJobGbCd, emrgncyOrder) { }</script>
<tr class="Lfirst" onclick="fn_dds_open('2604254', '00', '20', 'N');" onKeyPress="fn_dds_open('N');">
<tr onclick="fn_dds_open('2604254', '01', '20', 'N');">
<tr onclick="fn_dds_open('2604999', '03', '10', 'N');">
"""
EMPTY_LIST_HTML = ('<a href="/ebid.et.tp.cmd.BidMasterListCmd.dev">입찰공고</a>'
                   '<td>조회된 결과가 없습니다.</td>')


def _att(orig: str, stamp: str = "20261125173924720") -> str:
    stem, ext = orig.rsplit(".", 1)
    server = f"{stem}_{stamp}.{ext}"
    return (f'<a href="javascript:fn_dds_open(\'80\',\'{server}\', '
            f'\'/attachEBID/bidinfo/{server}\',\'{orig}\');" class="attach"> {orig} </a>')


DETAIL_HTML = "".join([
    _att("(공고첨부) LH 퇴직자 재직현황 등 양식.hwpx"),
    _att("(공고첨부)과업내용서(시흥거모 책임감리용역).hwp"),
    _att("(공고첨부)사업수행능력평가지침 엑셀양식_정정.xlsx"),
    _att("입찰공고문(시흥거모 책임감리용역).hwpx", "20261120101010101"),
    _att("(정정공고)입찰공고문(시흥거모 책임감리용역).hwpx", "20261201090909090"),
])


def test_parse_list_rows_and_latest():
    rows = L.parse_list_rows(LIST_HTML, "2604254")
    assert rows == [("2604254", "00", "20"), ("2604254", "01", "20")]
    assert L.latest_row(rows) == ("2604254", "01", "20")
    assert L.parse_list_rows(EMPTY_LIST_HTML, "2604254") == [] and L.latest_row([]) is None


def test_parse_attachments_and_pick_notice():
    atts = L.parse_attachments(DETAIL_HTML + DETAIL_HTML)   # 같은 줄이 두 번 나와도 한 번
    assert len(atts) == 5
    assert atts[0] == ("(공고첨부) LH 퇴직자 재직현황 등 양식_20261125173924720.hwpx",
                       "(공고첨부) LH 퇴직자 재직현황 등 양식.hwpx")
    # 「공고문」 가운데 정정공고문을 먼저 — 양식 · 엑셀 · 과업내용서는 고르지 않는다
    assert L.pick_notice(atts)[1] == "(정정공고)입찰공고문(시흥거모 책임감리용역).hwpx"
    assert L.pick_notice([a for a in atts if "정정공고" not in a[1]])[1] \
        == "입찰공고문(시흥거모 책임감리용역).hwpx"


def test_pick_notice_rules():
    def a(name):
        return ("x_20261201000000000." + name.rsplit(".", 1)[1], name)
    # 「공고문」이 없으면 「공고」, 양식 · 서식은 빼고
    assert L.pick_notice([a("공고 첨부 서식.hwp"), a("등록_전자입찰공고 [2604293].hwp")])[1] \
        == "등록_전자입찰공고 [2604293].hwp"
    # PDF · 압축 등 읽을 수 없는 형식만 있으면 없음
    assert L.pick_notice([a("입찰공고문.pdf"), a("입찰공고문.zip")]) is None
    assert L.pick_notice([a("(공고첨부) 입찰공고문 양식.hwpx")]) is None
    assert L.pick_notice([]) is None



def test_pick_notice_correction_notice_only():
    def a(name):
        return ("x_20261201000000000." + name.rsplit(".", 1)[1], name)
    assert L.is_correction_notice("(정정공고)입찰공고문(시흥거모).hwpx")
    assert L.is_correction_notice("입찰공고문(정정).hwp") and L.is_correction_notice("정정공고.pdf")
    assert not L.is_correction_notice("(공고첨부)사업수행능력 평가지침 안내서(시흥거모)_정정.hwpx")
    # 정정공고문이 PDF 로만 있으면 남아 있는 옛 공고문(HWP)을 고르지 않는다
    assert L.pick_notice([a("입찰공고문(시흥거모).hwp"), a("(정정공고)입찰공고문(시흥거모).pdf")])         is None
    # 정정 첨부(안내서 등)만 있고 정정공고문은 없으면 평소대로
    assert L.pick_notice([a("입찰공고문.hwp"), a("(공고첨부)평가지침 안내서_정정.hwpx")])[1]         == "입찰공고문.hwp"
    # 읽을 수 있는 정정공고문이 둘이면 어느 것이 지금 것인지 모른다 — 고르지 않는다
    assert L.pick_notice([a("(정정공고)입찰공고문.hwp"), a("(2차 정정공고)입찰공고문.hwpx")]) is None
    assert L.pick_notice([a("입찰공고문.hwp"), a("(정정공고)입찰공고문.hwpx"),
                          a("(정정공고)입찰공고문.pdf")])[1] == "(정정공고)입찰공고문.hwpx"
    # 변경공고도 정정과 같이 — 「용도변경 공사」 같은 공사 이름은 아니다
    assert L.is_correction_notice("변경공고문(시흥거모).pdf")
    assert not L.is_correction_notice("입찰공고문(○○지구 용도변경 공사).hwp")
    assert L.pick_notice([a("입찰공고문(시흥거모).hwp"), a("변경공고문(시흥거모).pdf")]) is None
    assert L.pick_notice([a("입찰공고문(○○지구 용도변경 공사).hwp")])[1] \
        == "입찰공고문(○○지구 용도변경 공사).hwp"


def test_pick_notice_holds_when_several_candidates():
    def a(name):
        return ("x_20261201000000000." + name.rsplit(".", 1)[1], name)
    # 공고문 후보가 둘이면 어느 것이 지금 것인지 모른다 — 고르지 않는다
    assert L.pick_notice([a("입찰공고문.hwp"), a("입찰공고문(변경).hwp")]) is None
    assert len(L.notice_candidates([a("입찰공고문.hwp"), a("입찰공고문(변경).hwp")])) == 2
    # 「(공고첨부)」 첨부는 후보가 아니다 — 「공고」 급으로 내려가도 하나로 모인다
    assert L.pick_notice([a("전자입찰공고 [2604293].hwp"), a("(공고첨부) 과업내용서.hwp"),
                          a("(공고첨부)사업수행능력평가지침 안내서_정정.hwpx")])[1] \
        == "전자입찰공고 [2604293].hwp"


# ── HWP · HWPX 본문 ─────────────────────────────────────────────────────────
def test_hwp_text_compressed_sections_and_controls():
    sec0 = (_rec(66, b"\0" * 22) + _para("입찰 안내") + _rec(68, b"\x01" * 18)
            + _para("나.\t낙찰하한율(88.745%)미만 입찰자는 적격심사 대상에서 제외합니다."))
    sec1 = _para("* 낙찰하한율인 예정가격 대비 88.745% 미만인 입찰업체는 제외", ctrl=False)
    text = L.document_text(_hwp([sec0, sec1], flags=1))
    assert "입찰 안내" in text and "나.\t낙찰하한율(88.745%)미만" in text
    assert L.decide(L.extract_lower_rates(text)) == ("ok", 88.745, "2곳 일치")


def test_hwp_text_big_uncompressed_section_long_record():
    long_text = "가나다라마바사아자차" * 300                      # 6,000바이트 — 확장 크기 레코드
    sec0 = _para(long_text) + _para("낙찰하한율(예정가격 대비 86.245%)이상")
    assert len(sec0) >= 4096                                   # 미니 스트림이 아닌 일반 칸
    text = L.hwp_text(_hwp([sec0], flags=0))
    assert long_text in text and L.extract_lower_rates(text) == [86.245]


def test_ole_streams_roundtrip_big_and_small():
    big = bytes((i * 37 + 11) % 256 for i in range(9000))
    small = b"small stream"
    st = L._ole_streams(_cfb({"Big": big, "Dir/Small": small, "Dir/Sub/Tiny": b"t"}))
    assert st["Big"] == big and st["Dir/Small"] == small and st["Dir/Sub/Tiny"] == b"t"


def test_hwp_distribution_or_password_document_is_rejected():
    for flags in (0b11, 0b101):
        with pytest.raises(ValueError):
            L.hwp_text(_hwp([_para("낙찰하한율(88.745%)")], flags=flags))


def test_hwpx_text_keeps_numbers_split_across_runs():
    xml = ('<hs:sec><hp:p><hp:run><hp:t>나. 낙찰하한율(</hp:t></hp:run><hp:run><hp:t>89.'
           '</hp:t></hp:run><hp:run><hp:t>745%) 미만 입찰자는 제외</hp:t></hp:run></hp:p>'
           '<hp:p><hp:run><hp:t>다음 문단 12.5%</hp:t></hp:run></hp:p></hs:sec>')
    text = L.document_text(_hwpx([xml]))
    assert "낙찰하한율(89.745%) 미만" in text
    assert L.extract_lower_rates(text) == [89.745]   # 머리(header.xml)는 읽지 않는다


def test_document_text_rejects_other_formats():
    for data in (b"%PDF-1.4 ...", b"<html><body>error</body></html>", b""):
        with pytest.raises(ValueError):
            L.document_text(data)


# ── 받아 오기 흐름 (가짜 세션) ──────────────────────────────────────────────
class _Resp:
    def __init__(self, body, ctype="text/html;charset=UTF-8", status=200):
        self.content = body if isinstance(body, bytes) else body.encode("utf-8")
        self.text = body if isinstance(body, str) else body.decode("latin-1")
        self.headers = {"Content-Type": ctype}
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Session:
    def __init__(self, list_html=LIST_HTML, detail_html=DETAIL_HTML, doc=None, fail=()):
        self.list_html, self.detail_html, self.fail = list_html, detail_html, list(fail)
        self.doc = doc if doc is not None else _hwp(
            [_para("나. 낙찰하한율(88.745%)미만 입찰자는 적격심사 대상에서 제외")])
        self.calls = []

    def post(self, url, data=None, timeout=None, headers=None):
        path = url.rsplit("/", 1)[-1]
        self.calls.append((path, dict(data or {})))
        if self.fail:
            exc = self.fail.pop(0)
            if exc:
                raise exc
        if path == L.LIST_PATH:
            return _Resp(self.list_html)
        if path in L.DETAIL_PATHS.values():
            return _Resp(self.detail_html)
        if path == L.DOWNLOAD_PATH:
            return _Resp(self.doc, "application/octet-stream")
        raise AssertionError(path)


def _paths(sess):
    return [c[0] for c in sess.calls]


def _fetch(sess, prev=None):
    return L.fetch_notice_lower(sess, "2604254", prev, pause=0, sleep=lambda s: None)


def test_fetch_reads_latest_degree_notice():
    sess = _Session()
    res = _fetch(sess)
    assert res == {"bid_degree": "01", "job_code": "20", "status": "ok", "lower_rate": 88.745,
                   "file_name": "(정정공고)입찰공고문(시흥거모 책임감리용역).hwpx",
                   "note": "1곳 일치 · A금액 없음 · 낙찰제외기준금액 없음 · 98% 기준 없음",
                   "a_amount": None, "excl_base": None, "rule98_eok": None,
                   "parser_ver": L.PARSER_VERSION}
    assert _paths(sess) == [L.LIST_PATH, L.DETAIL_PATHS["20"], L.DOWNLOAD_PATH]
    assert sess.calls[0][1] == {"s_bidNum": "2604254"}
    assert sess.calls[1][1] == {"bidNum": "2604254", "bidDegree": "01", "cstrtnJobGbCd": "20",
                                "emrgncyOrder": "N"}
    dl = sess.calls[2][1]
    assert dl["download.filename"] == "(정정공고)입찰공고문(시흥거모책임감리용역).hwpx"  # 빈칸 뺌
    assert dl["download.savedname"] == \
        "(정정공고)입찰공고문(시흥거모 책임감리용역)_20261201090909090.hwpx"


def test_fetch_reuses_cache_when_degree_and_parser_same():
    prev = {"bid_degree": "01", "status": "ok", "lower_rate": 88.745, "file_name": "f.hwpx",
            "note": "1곳 일치", "parser_ver": L.PARSER_VERSION}
    sess = _Session()
    res = _fetch(sess, prev)
    assert _paths(sess) == [L.LIST_PATH]                       # 목록만
    assert res["status"] == "ok" and res["lower_rate"] == 88.745 and res["bid_degree"] == "01"
    for st in ("none", "ambiguous", "nofile", "unreadable"):
        sess = _Session()
        assert _fetch(sess, {**prev, "status": st})["status"] == st
        assert _paths(sess) == [L.LIST_PATH]


@pytest.mark.parametrize("change", [
    {"bid_degree": "00"},                       # 정정공고로 차수가 바뀜
    {"parser_ver": L.PARSER_VERSION - 1},       # 읽는 법이 바뀜
    {"parser_ver": None},
    {"status": "error"},                        # 실패는 굳지 않는다
    {"status": "notfound"},
])
def test_fetch_rereads_notice(change):
    prev = {"bid_degree": "01", "status": "ok", "lower_rate": 87.0, "file_name": "f.hwpx",
            "note": "", "parser_ver": L.PARSER_VERSION, **change}
    sess = _Session()
    res = _fetch(sess, prev)
    assert _paths(sess) == [L.LIST_PATH, L.DETAIL_PATHS["20"], L.DOWNLOAD_PATH]
    assert res["lower_rate"] == 88.745


def test_fetch_notfound_and_unknown_code():
    assert _fetch(_Session(list_html=EMPTY_LIST_HTML))["status"] == "notfound"
    html = LIST_HTML.replace("'2604254', '01', '20'", "'2604254', '01', '77'")
    res = _fetch(_Session(list_html=html))
    assert res["status"] == "nofile" and "77" in res["note"]


def test_fetch_list_page_not_list_raises_plain_error():
    with pytest.raises(RuntimeError) as ei:
        _fetch(_Session(list_html="<html>시스템 점검 중입니다</html>"))
    assert not isinstance(ei.value, L.NoticeFetchError)        # 차수 확인 전 실패


@pytest.mark.parametrize("kwargs", [
    {"detail_html": "<html>세션이 만료되었습니다</html>"},      # 첨부 0건 — 비정상 화면
    {"doc": b"<html><body>error</body></html>"},              # 공고문 대신 다른 응답
    {"fail": [None, ConnectionError("끊김"), ConnectionError("또 끊김")]},  # 상세 두 번 실패
])
def test_fetch_failures_after_list_carry_degree(kwargs):
    with pytest.raises(L.NoticeFetchError) as ei:
        _fetch(_Session(**kwargs))
    assert ei.value.degree == "01" and ei.value.code == "20"


def test_fetch_nofile_and_unreadable_are_final_statuses():
    only_pdf = _att("입찰공고문(시흥거모).pdf") + _att("과업내용서.hwp")
    res = _fetch(_Session(detail_html=only_pdf))
    assert res["status"] == "nofile" and "과업내용서.hwp" in res["note"]
    res = _fetch(_Session(doc=_hwp([_para("낙찰하한율(88.745%)")], flags=0b101)))
    assert res["status"] == "unreadable" and res["file_name"].startswith("(정정공고)")
    broken = b"\xd0\xcf\x11\xe0" + b"\0" * 100                # OLE 머리만 — 본문 읽기 실패
    assert _fetch(_Session(doc=broken))["status"] == "unreadable"
    corr_pdf = (_att("입찰공고문(시흥거모 책임감리용역).hwpx")
                + _att("(정정공고)입찰공고문(시흥거모 책임감리용역).pdf"))
    sess = _Session(detail_html=corr_pdf)
    res = _fetch(sess)
    assert res["status"] == "nofile" and res["note"].startswith("정정·변경공고문을 고를 수 없음")
    assert _paths(sess) == [L.LIST_PATH, L.DETAIL_PATHS["20"]]   # 옛 공고문을 받지 않음
    two = _att("입찰공고문(시흥거모).hwp") + _att("입찰공고문(시흥거모)(변경).hwpx")
    res = _fetch(_Session(detail_html=two))
    assert res["status"] == "nofile" and res["note"].startswith("공고문 후보 2개")


def test_fetch_ambiguous_and_none():
    two = _hwp([_para("가. 추정가격 10억 이상: 낙찰하한율(89.745%)"),
                _para("나. 추정가격 10억 미만: 낙찰하한율(88.745%)")])
    res = _fetch(_Session(doc=two))
    assert res["status"] == "ambiguous" and res["lower_rate"] is None
    res = _fetch(_Session(doc=_hwp([_para("최저가 입찰자를 낙찰자로 결정합니다")])))
    assert res["status"] == "none" and res["lower_rate"] is None
    banded = _hwp([_para("나. 낙찰하한율 88.745%(추정가격 10억원 미만), 87.745%(10억원 이상)")])
    res = _fetch(_Session(doc=banded))
    assert res["status"] == "ambiguous" and "87.745" in res["note"] and "88.745" in res["note"]


def test_post_retries_once_then_raises():
    slept = []
    sess = _Session(fail=[ConnectionError("끊김")])
    r = L._post(sess, L.LIST_PATH, {"s_bidNum": "1"}, "ref", sleep=slept.append)
    assert "BidMasterListCmd" in r.text and slept == [3] and len(sess.calls) == 2
    sess = _Session(fail=[ConnectionError("1"), ConnectionError("2")])
    with pytest.raises(ConnectionError):
        L._post(sess, L.LIST_PATH, {}, "ref", sleep=lambda s: None)


# ── 공사 공고문의 A금액 · 낙찰제외기준금액 · 98% 기준 (2026-12-15) ──────────────────
# 문형은 2026-12-15 LH 시설공사 공고문(2604486 · 2604518 · 2604479)에서 옮겼다.
_GONGSA = (
    "8. 예정가격 결정방법 가. 복수예비가격은 기초금액에서 A금액을 제외한 금액의 98%~102% 범위 내에서 "
    "작성 후 A금액을 합산하며 … ※ A금액(가격점수제외금액) : 173,855,737원(국민건강보험료, "
    "국민연금보험료, 노인장기요양보험료, 산업안전보건관리비, 퇴직공제부금비 합계) "
    "10. 적격심사 및 낙찰자 결정 가. 예정가격이 100억원 미만인 경우에는 입찰가격이 예정가격 중 "
    "재료비‧노무비‧경비 및 이에 대한 부가가치세를 합산한 금액[낙찰제외기준금액에 대하여 기초금액 대비 "
    "예정가격 사정율을 적용한 금액]의 98% 미만인 경우에는 낙찰자 및 심사대상에서 제외됩니다. "
    "※ 낙찰제외기준금액 : 3,166,238,232원(기초금액 중 재료비·노무비·경비 및 이에 대한 부가가치세를 "
    "합산한 금액)")


def test_cost_terms_colon_form():
    r = L.extract_cost_terms(_GONGSA)
    assert (r["a_amount"], r["excl_base"], r["rule98_eok"]) == (173855737, 3166238232, 100)
    assert r["cost_note"] == "A금액 ok · 낙찰제외기준금액 ok · 98% 기준 100억 미만"


def test_cost_terms_parenthesis_and_trailing_amount_forms():
    """「낙찰제외기준금액(N원)에 대하여」(2604518) · A금액 설명 끝의 「합계(N원)」 꼴."""
    t = ("A금액(가격심사제외 금액) : 국민연금, 건강보험, 퇴직공제부금비, 노인장기요양보험, "
         "산업안전보건관리비의 합계(709,179,654원) 나. 기초금액은 … 가. 예정가격이 100억원 미만인 "
         "경우에는 … 금액[낙찰제외기준금액(8,684,817,477원)에 대하여 기초금액 대비 예정가격 사정율을 "
         "적용한 금액]의 98% 미만인 경우에는 낙찰자 및 심사대상에서 제외됩니다. ※ 낙찰제외기준금액 : "
         "기초금액 중 재료비·노무비·경비 및 이에 대한 부가가치세를 합산한 금액 나. 본 공사의 "
         "적격심사는 … 추정가격 100억원 미만 50억원 이상인 공사의 평가기준")
    r = L.extract_cost_terms(t)
    assert (r["a_amount"], r["excl_base"], r["rule98_eok"]) == (709179654, 8684817477, 100)


def test_cost_terms_service_notice_has_none():
    r = L.extract_cost_terms("낙찰하한율 : 88.745% 용역 적격심사 세부기준에 따라 …")
    assert (r["a_amount"], r["excl_base"], r["rule98_eok"]) == (None, None, None)
    assert r["cost_note"] == "A금액 없음 · 낙찰제외기준금액 없음 · 98% 기준 없음"
    assert L.extract_cost_terms(None)["a_amount"] is None


def test_cost_terms_ambiguous_values_are_dropped():
    """값이 둘 이상이면 고르지 않는다 — 금액 하나 차이가 하한선을 옮긴다."""
    t = _GONGSA + " ※ A금액(가격점수제외금액) : 180,000,000원"
    r = L.extract_cost_terms(t)
    assert r["a_amount"] is None and r["excl_base"] == 3166238232
    assert r["cost_note"].startswith("A금액 여러 값")


def test_cost_terms_98_phrase_without_price_limit_is_zero():
    """98% 문구는 있는데 「예정가격이 N억원 미만」이 없거나 둘 이상이면 0(엔진은 적용으로 본다)."""
    t = _GONGSA.replace("예정가격이 100억원 미만인 경우에는", "다음의 경우에는")
    assert L.extract_cost_terms(t)["rule98_eok"] == 0
    t2 = _GONGSA + " 예정가격이 300억원 미만인 공사"
    assert L.extract_cost_terms(t2)["rule98_eok"] == 0
    # 98% 문구가 없으면 None — 복수예비가격의 「98%~102%」는 98% 기준이 아니다
    t3 = "복수예비가격은 기초금액에서 A금액을 제외한 금액의 98%~102% 범위 … 낙찰제외기준금액 : 1,000,000,000원"
    assert L.extract_cost_terms(t3)["rule98_eok"] is None


def test_cost_terms_several_amounts_after_one_label_are_held():
    """이름표 뒤에 항목별 금액 · 기초금액이 먼저 나오면 고르지 않는다(타스 10차)."""
    t = ("※ A금액(가격점수제외금액) : 국민연금 12,345,678원, 건강보험 23,456,789원 … 합산액(173,855,737원) "
         "예정가격이 100억원 미만인 경우에는 … 98% 미만인 경우에는 낙찰자 및 심사대상에서 제외 "
         "※ 낙찰제외기준금액 : 3,166,238,232원")
    r = L.extract_cost_terms(t)
    assert r["a_amount"] is None and r["excl_base"] == 3166238232
    assert r["cost_note"].startswith("A금액 여러 금액")
    t2 = ("※ A금액(가격점수제외금액) : 173,855,737원 … 예정가격이 100억원 미만인 경우에는 … 98% 미만인 "
          "경우에는 제외 ※ 낙찰제외기준금액 : 기초금액(4,625,000,000원) 중 재료비·노무비·경비 … "
          "합산한 금액(3,166,238,232원)")
    r2 = L.extract_cost_terms(t2)
    assert r2["a_amount"] == 173855737 and r2["excl_base"] is None
    assert "낙찰제외기준금액 여러 금액" in r2["cost_note"]


def test_cost_terms_window_stops_at_next_label():
    """A금액 바로 뒤에 낙찰제외기준금액이 이어져도 그 금액을 A금액 쪽에 세지 않는다."""
    t = ("※ A금액(가격점수제외금액) : 173,855,737원 ※ 낙찰제외기준금액 : 3,166,238,232원 "
         "예정가격이 100억원 미만인 경우에는 … 98% 미만인 경우에는 제외")
    r = L.extract_cost_terms(t)
    assert (r["a_amount"], r["excl_base"], r["rule98_eok"]) == (173855737, 3166238232, 100)
