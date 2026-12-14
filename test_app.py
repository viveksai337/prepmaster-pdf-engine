"""Tests for the PrepMaster PDF Engine HTTP layer.

Run:  python -m pytest server/pdf_engine/test_app.py -q
The heavy tools (LibreOffice, Ghostscript …) are replaced with fakes here;
the real conversions are checked on the deployed Space.
"""

import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

os.environ["PM_ENGINE_KEY"] = "test-key"
os.environ["PM_WORK"] = tempfile.mkdtemp()
os.environ["PM_PER_MINUTE"] = "1000"
sys.path.insert(0, str(Path(__file__).parent))

import app as engine  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(engine.app)
H = {"X-API-Key": "test-key"}


def fake_upper(files, out, o):
    p = out / (files[0].stem + ".txt")
    p.write_bytes(files[0].read_bytes().upper())
    return [p]


def fake_two(files, out, o):
    a, b = out / "a.txt", out / "b.txt"
    a.write_text("one")
    b.write_text("two " + o.get("note", ""))
    return [a, b]


def fake_user_error(files, out, o):
    raise engine.EngineError("This PDF is too damaged to repair.")


def fake_crash(files, out, o):
    raise RuntimeError("secret internal path /home/user/x")


engine.OPS.update({"t-upper": fake_upper, "t-two": fake_two, "t-err": fake_user_error, "t-crash": fake_crash})


def post(op, files=(("file", ("hello.txt", b"hello")),), data=None, headers=H):
    return client.post(f"/v1/{op}", files=list(files), data=data or {}, headers=headers)


def jobs_left():
    return [p for p in engine.WORK.iterdir() if p.is_dir() and p.name != "lo_profile" and len(p.name) == 32]


def test_health_needs_no_key():
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "UP" and body["keyed"] is True
    assert "office-to-pdf" in body["ops"] and "compress" in body["ops"]


def test_key_is_required():
    assert post("t-upper", headers={}).status_code == 401
    assert post("t-upper", headers={"X-API-Key": "wrong"}).status_code == 401


def test_unknown_operation():
    assert post("nope").status_code == 404


def test_no_file():
    r = client.post("/v1/t-upper", data={"x": "1"}, headers=H)
    assert r.status_code == 400
    assert "No file" in r.json()["error"]


def test_single_result_comes_back_as_the_file():
    r = post("t-upper")
    assert r.status_code == 200
    assert r.content == b"HELLO"
    assert 'filename="hello.txt"' in r.headers["content-disposition"]
    assert r.headers["cache-control"] == "no-store"


def test_several_results_come_back_as_a_zip_and_fields_reach_the_op():
    r = post("t-two", data={"note": "hi"})
    assert r.status_code == 200
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert sorted(z.namelist()) == ["a.txt", "b.txt"]
    assert z.read("b.txt") == b"two hi"


def test_user_errors_are_shown_plainly():
    r = post("t-err")
    assert r.status_code == 422
    assert r.json()["error"] == "This PDF is too damaged to repair."


def test_crashes_do_not_leak_internals():
    r = post("t-crash")
    assert r.status_code == 500
    assert "/home/user" not in r.text


def test_size_limit(monkeypatch):
    monkeypatch.setattr(engine, "MAX_BYTES", 10)
    r = post("t-upper", files=(("file", ("big.txt", b"x" * 50)),))
    assert r.status_code == 413


def test_rate_limit(monkeypatch):
    monkeypatch.setattr(engine, "PER_MINUTE", 2)
    engine._hits.clear()
    codes = [post("t-upper", headers={**H, "X-Forwarded-For": "9.9.9.9"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]
    engine._hits.clear()


def test_temp_files_are_deleted():
    post("t-upper")
    post("t-err")
    post("t-crash")
    assert jobs_left() == []


def test_file_names_cannot_escape():
    assert engine._safe_name("../../etc/passwd", "f") == "passwd"
    assert engine._safe_name("..\\..\\boot.ini", "f") not in ("", "..")
    assert engine._safe_name("", "file0") == "file0"
    assert "/" not in engine._safe_name("a/b/c.pdf", "f")


def test_page_ranges_for_pdf2docx():
    assert engine._pages("") == (None, None)
    assert engine._pages("3-7") == (2, 7)
    assert engine._pages("5") == (4, 5)
    assert engine._pages("-4") == (0, 4)
    assert engine._pages("2-") == (1, None)


def test_ocr_languages_are_whitelisted():
    assert engine._langs({"languages": "tel+eng"}) == "tel+eng"
    assert engine._langs({"languages": "hin; rm -rf /"}) == "hin"
    assert engine._langs({}) == "eng"


def test_office_convert_checks_target(tmp_path):
    src = tmp_path / "a.docx"
    src.write_bytes(b"x")
    try:
        engine.op_office_convert([src], tmp_path, {"to": "exe"})
        raise AssertionError("should refuse")
    except engine.EngineError as e:
        assert e.status == 400
    try:
        engine.op_office_convert([src], tmp_path, {"to": "docx"})
        raise AssertionError("should refuse")
    except engine.EngineError as e:
        assert "already" in e.message


def _docx(body: str, path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", f'<w:document xmlns:w="w"><w:body>{body}</w:body></w:document>')
    return path


def test_pdf_to_word_tidy_up_fixes_bullets_and_list_numbers(tmp_path):
    sym = '<w:r><w:rPr><w:rFonts w:ascii="Symbol" w:hAnsi="Symbol" w:eastAsia="Symbol"/></w:rPr><w:t>\uf0b7</w:t></w:r>'
    sym2 = sym.replace("\uf0b7", "\ufffd")
    num = '<w:r><w:rPr><w:sz w:val="22"/></w:rPr><w:t>1.</w:t></w:r><w:r><w:rPr><w:sz w:val="22"/></w:rPr><w:t xml:space="preserve">Compute the times </w:t></w:r>'
    body = (f'<w:p><w:pPr><w:tabs><w:tab w:pos="622" w:val="left"/></w:tabs></w:pPr>{sym}<w:r><w:tab/></w:r><w:r><w:t>FCFS</w:t></w:r></w:p>'
            f'<w:p><w:pPr><w:tabs><w:tab w:pos="622" w:val="left"/></w:tabs></w:pPr>{sym2}<w:r><w:tab/></w:r><w:r><w:t>SJF</w:t></w:r></w:p>'
            f'<w:p><w:pPr><w:ind w:left="262" w:right="10"/></w:pPr>{num}</w:p>')
    p = _docx(body, tmp_path / "a.docx")
    engine._fix_word(p, 14.0)
    xml = zipfile.ZipFile(p).read("word/document.xml").decode()
    assert "\uf0b7" not in xml and "\ufffd" not in xml and xml.count("•") == 2
    assert 'w:ascii="Arial"' in xml and "Symbol" not in xml
    # "1." then a tab, with a stop 14 pt after the indent.
    assert "<w:t>1.</w:t></w:r><w:r><w:tab/></w:r>" in xml
    assert f'<w:tab w:pos="{262 + 280}" w:val="left"/>' in xml
    # The bullet paragraph already had its tab: nothing added there.
    assert xml.count("<w:tab/>") == 3


def test_marker_gap_is_measured_from_the_pdf(tmp_path):
    fitz = __import__("fitz")
    d = fitz.open()
    pg = d.new_page()
    for i, y in enumerate((100, 120, 140), 1):
        pg.insert_text((72, y), f"{i}.", fontsize=11)
        pg.insert_text((90, y), "Item text here", fontsize=11)
    d.save(tmp_path / "l.pdf")
    assert abs(engine._marker_gap(tmp_path / "l.pdf") - 18) < 1.5


def test_symbol_font_unicode_bullets_and_glued_bullets(tmp_path):
    sym = '<w:r><w:rPr><w:rFonts w:ascii="Symbol" w:hAnsi="Symbol"/></w:rPr><w:t>\u2022</w:t></w:r>'
    greek = '<w:r><w:rPr><w:rFonts w:ascii="Symbol" w:hAnsi="Symbol"/></w:rPr><w:t>a</w:t></w:r>'
    body = (f'<w:p><w:pPr></w:pPr>{sym}<w:r><w:t>Shortest Job First</w:t></w:r></w:p>'
            f'<w:p><w:pPr></w:pPr>{greek}<w:r><w:t> = 2</w:t></w:r></w:p>')
    p = _docx(body, tmp_path / "b.docx")
    engine._fix_word(p, 18.0)
    xml = zipfile.ZipFile(p).read("word/document.xml").decode()
    first, second = xml.split("</w:p>")[:2]
    # A real bullet in the Symbol font is moved to Arial and gets a tab.
    assert 'w:ascii="Arial"' in first and "Symbol" not in first
    assert "<w:t>\u2022</w:t></w:r><w:r><w:tab/></w:r>" in first
    # Symbol-font letters (Greek alpha) are left alone.
    assert 'w:ascii="Symbol"' in second and "<w:tab/>" not in second
