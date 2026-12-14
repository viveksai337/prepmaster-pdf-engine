"""PrepMaster PDF Engine — the online engine of the All-in-One File Tools.

The PrepMaster app works on the phone first. It sends a file here only when
the student has allowed online processing and the job needs desktop-grade
tools the phone does not have:

* LibreOffice   — Word / Excel / PowerPoint -> PDF with the real layout,
                  DOC <-> DOCX, XLS <-> XLSX, PPT <-> PPTX, PDF -> PowerPoint
* pdf2docx      — PDF -> editable Word that keeps the page layout
* pdfplumber    — PDF tables -> Excel
* Ghostscript   — strong compression, grayscale
* qpdf          — repair, Fast Web View (linearize)
* OCRmyPDF      — searchable PDF / PDF/A with Tesseract (Indian languages too)
* WeasyPrint    — HTML -> PDF with the page's CSS

Every request needs the shared key in the ``X-API-Key`` header. Files live in
a private temporary folder for the one request and are deleted as soon as the
answer has been sent; nothing is logged except the operation name, size and
time.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from collections import deque
from pathlib import Path
from typing import Callable

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile

VERSION = "1.0.0"
KEY = os.environ.get("PM_ENGINE_KEY") or os.environ.get("SECURITY_CUSTOMGLOBALAPIKEY") or ""
MAX_BYTES = int(os.environ.get("PM_MAX_MB", "100")) * 1024 * 1024
MAX_FILES = 20
PER_MINUTE = int(os.environ.get("PM_PER_MINUTE", "20"))
JOB_TIMEOUT = int(os.environ.get("PM_JOB_TIMEOUT", "300"))
# Render's free plan has 512 MB and 0.1 CPU: set PM_JOBS=1, PM_OCR_JOBS=1, PM_MAX_MB=50 there.
OCR_JOBS = max(1, int(os.environ.get("PM_OCR_JOBS", "2")))
WORK = Path(os.environ.get("PM_WORK", tempfile.gettempdir())) / "pm_engine"
WORK.mkdir(parents=True, exist_ok=True)

log = logging.getLogger("pm_engine")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


# Two jobs at a time on the free 2-vCPU machine; LibreOffice one at a time.
_jobs = asyncio.Semaphore(int(os.environ.get("PM_JOBS", "2")))
_office_lock = threading.Lock()
_hits: dict[str, deque] = {}


class EngineError(Exception):
    """A problem with the student's file — shown to them as it is."""

    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.message = message
        self.status = status


# ───────────────────────────── helpers ─────────────────────────────


def _run(cmd: list[str], timeout: int = JOB_TIMEOUT, ok: tuple[int, ...] = (0,), env: dict | None = None) -> subprocess.CompletedProcess:
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired as e:
        raise EngineError("The file took too long to process. Try a smaller file.", 504) from e
    if p.returncode not in ok:
        tail = (p.stderr or p.stdout or b"").decode("utf-8", "replace").strip().splitlines()[-3:]
        log.warning("%s failed (%s): %s", cmd[0], p.returncode, " | ".join(tail))
        raise EngineError(f"{Path(cmd[0]).name} could not process this file.")
    return p


def _ext(p: Path) -> str:
    return p.suffix.lower().lstrip(".")


def _want(files: list[Path], exts: set[str], what: str) -> Path:
    for f in files:
        if _ext(f) in exts:
            return f
    raise EngineError(f"Send {what}.", 400)


def _office(src: Path, out_dir: Path, target: str, infilter: str | None = None) -> Path:
    """LibreOffice headless conversion. ``target`` is "pdf" or "ext:Filter"."""
    profile = WORK / "lo_profile"
    cmd = [
        "soffice",
        f"-env:UserInstallation=file://{profile}",
        "--headless",
        "--norestore",
        "--nolockcheck",
        "--nodefault",
    ]
    if infilter:
        cmd.append(f"--infilter={infilter}")
    cmd += ["--convert-to", target, "--outdir", str(out_dir), str(src)]
    with _office_lock:
        _run(cmd)
    ext = target.split(":")[0]
    out = out_dir / f"{src.stem}.{ext}"
    if not out.exists() or out.stat().st_size == 0:
        raise EngineError("LibreOffice could not convert this file. Is it damaged or password-protected?")
    return out


# ───────────────────────────── operations ─────────────────────────────

OFFICE_IN = {"doc", "docx", "odt", "rtf", "txt", "xls", "xlsx", "ods", "csv", "ppt", "pptx", "odp", "pps", "ppsx"}
TO_FILTER = {
    "docx": "docx:MS Word 2007 XML",
    "doc": "doc:MS Word 97",
    "odt": "odt",
    "rtf": "rtf",
    "xlsx": "xlsx:Calc MS Excel 2007 XML",
    "xls": "xls:MS Excel 97",
    "ods": "ods",
    "pptx": "pptx:Impress MS PowerPoint 2007 XML",
    "ppt": "ppt:MS PowerPoint 97",
    "odp": "odp",
}
OCR_LANGS = {
    "eng", "hin", "tel", "tam", "kan", "mal", "ben", "guj", "mar", "pan", "urd", "ori", "san",
    "chi_sim", "jpn", "kor", "fra", "deu", "spa", "ara",
}


def op_office_to_pdf(files: list[Path], out: Path, o: dict) -> list[Path]:
    src = _want(files, OFFICE_IN, "a Word, Excel, PowerPoint or text file")
    return [_office(src, out, "pdf")]


def op_office_convert(files: list[Path], out: Path, o: dict) -> list[Path]:
    to = (o.get("to") or "").lower()
    if to not in TO_FILTER:
        raise EngineError(f"Unknown target format '{to}'.", 400)
    src = _want(files, OFFICE_IN, "an Office file")
    if _ext(src) == to:
        raise EngineError(f"The file is already .{to}.", 400)
    return [_office(src, out, TO_FILTER[to])]


def _pages(spec: str | None) -> tuple[int | None, int | None]:
    """'3-7' -> (2, 7) zero-based start, exclusive end for pdf2docx; empty = all."""
    if not spec:
        return None, None
    m = re.fullmatch(r"\s*(\d*)\s*-\s*(\d*)\s*", spec)
    if m:
        a = int(m.group(1)) - 1 if m.group(1) else 0
        b = int(m.group(2)) if m.group(2) else None
        return max(0, a), b
    if spec.strip().isdigit():
        n = int(spec.strip())
        return n - 1, n
    return None, None


def op_pdf_to_word(files: list[Path], out: Path, o: dict) -> list[Path]:
    from pdf2docx import Converter

    src = _want(files, {"pdf"}, "a PDF")
    dst = out / f"{src.stem}.docx"
    start, end = _pages(o.get("pages"))
    cv = Converter(str(src))
    try:
        cv.convert(str(dst), start=start or 0, end=end, multi_processing=False)
    except Exception as e:  # pdf2docx raises plain exceptions for odd files
        raise EngineError("This PDF could not be turned into Word. Is it a scan? Run OCR first.") from e
    finally:
        cv.close()
    try:
        _fix_word(dst, _marker_gap(src))
    except Exception:  # the tidy-up is a bonus; never lose the converted file
        log.warning("pdf-to-word tidy-up skipped", exc_info=True)
    return [dst]


# Symbol / Wingdings private-use characters that pdf2docx copies as they are
# (Word shows a box for them) -> the real Unicode character.
PUA_CHARS = {
    0xF0B7: "•", 0xF0B0: "•", 0xF06C: "•", 0xF0A7: "▪", 0xF0A8: "▪",
    0xF06E: "■", 0xF0A2: "■", 0xF076: "❖", 0xF0D8: "➢", 0xF0E0: "➢",
    0xF0E8: "➢", 0xF0FC: "✓", 0xF06F: "□", 0xF0B2: "○", 0xF02D: "-",
}
MARKER = re.compile(r"\(?\d{1,3}[.)]|\(?[a-zA-Z][.)]|\(?[ivxIVX]{1,5}[.)]")
BULLET = re.compile("[\u2022\u25aa\u25a0\u25a1\u25cb\u25e6\u2756\u27a2\u2713\u2023\u00b7-]")
SYMBOL_FONTS = re.compile(r'w:(ascii|hAnsi|eastAsia|cs)="(Symbol|Wingdings[^"]*|Webdings|ZapfDingbats)"')


def _marker_gap(pdf: Path) -> float:
    """Typical distance (pt) from a list number ("1.") to its text in the PDF."""
    import fitz

    gaps: list[float] = []
    with fitz.open(str(pdf)) as d:
        for page in list(d)[:20]:
            words = page.get_text("words")
            for i, w in enumerate(words[:-1]):
                nxt = words[i + 1]
                first = i == 0 or words[i - 1][6] != w[6] or words[i - 1][5] != w[5]
                if first and nxt[5] == w[5] and nxt[6] == w[6] and MARKER.fullmatch(w[4]):
                    gaps.append(nxt[0] - w[0])
    if not gaps:
        return 18.0
    gaps.sort()
    return max(6.0, min(72.0, gaps[len(gaps) // 2]))


def _fix_word(docx: Path, gap_pt: float) -> None:
    """Bullets as real characters; "1." followed by a tab to its text."""
    with zipfile.ZipFile(docx) as z:
        parts = {n: z.read(n) for n in z.namelist()}
    xml = parts["word/document.xml"].decode("utf-8")

    def run(m: re.Match) -> str:
        r = m.group(0)
        texts = re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>", r)
        symbol = SYMBOL_FONTS.search(r) is not None
        text = "".join(texts)
        # Unmapped Symbol glyphs arrive as U+FFFD; in a Symbol run that is a bullet.
        # Newer pdf2docx already writes "\u2022" but keeps the Symbol font, which
        # Word draws as a box: a Symbol run with no letters or digits is Unicode.
        unicode_bullets = symbol and text.strip() != "" and not any(c.isascii() and c.isalnum() for c in text)
        if not unicode_bullets and not any(0xF000 <= ord(c) <= 0xF0FF or (symbol and c == "\ufffd") for c in text):
            return r
        r = re.sub(r"[\uf000-\uf0ff]", lambda c: PUA_CHARS.get(ord(c.group(0)), "•"), r)
        if symbol:
            r = r.replace("\ufffd", "•")
        return SYMBOL_FONTS.sub(lambda f: f'w:{f.group(1)}="Arial"', r)

    xml = re.sub(r"<w:r>(?:(?!</w:r>).)*</w:r>", run, xml, flags=re.S)

    def para(m: re.Match) -> str:
        p = m.group(0)
        runs = list(re.finditer(r"<w:r>(?:(?!</w:r>).)*</w:r>", p, flags=re.S))
        inserts = []
        for a, b in zip(runs, runs[1:]):
            ta = "".join(re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>", a.group(0)))
            tb = "".join(re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>", b.group(0)))
            lead = MARKER.fullmatch(ta.strip()) or BULLET.fullmatch(ta.strip())
            if lead and tb and not tb[0].isspace() and "<w:tab/>" not in b.group(0):
                inserts.append(a.end())
        if not inserts:
            return p
        for at in reversed(inserts):
            p = p[:at] + "<w:r><w:tab/></w:r>" + p[at:]
        ind = re.search(r'<w:ind [^>]*w:left="(-?\d+)"', p)
        pos = (int(ind.group(1)) if ind else 0) + round(gap_pt * 20)
        stop = f'<w:tab w:pos="{pos}" w:val="left"/>'
        if "<w:tabs>" in p:
            return p.replace("<w:tabs>", "<w:tabs>" + stop, 1)
        return re.sub(r"<w:pPr>", "<w:pPr><w:tabs>" + stop + "</w:tabs>", p, count=1)

    xml = re.sub(r"<w:p[ >](?:(?!</w:p>).)*</w:p>", para, xml, flags=re.S)
    parts["word/document.xml"] = xml.encode("utf-8")
    tmp = docx.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n, b in parts.items():
            z.writestr(n, b)
    tmp.replace(docx)


def op_pdf_to_excel(files: list[Path], out: Path, o: dict) -> list[Path]:
    import pdfplumber
    from openpyxl import Workbook
    from openpyxl.styles import Font

    src = _want(files, {"pdf"}, "a PDF")
    one_sheet = str(o.get("oneSheet", "true")).lower() == "true"
    wb = Workbook()
    wb.remove(wb.active)
    found = 0
    all_ws = wb.create_sheet("Tables") if one_sheet else None
    with pdfplumber.open(str(src)) as pdf:
        for i, page in enumerate(pdf.pages, start=1):
            tables = page.extract_tables() or []
            if not tables:
                # Text columns: split lines on runs of 2+ spaces.
                text = page.extract_text(layout=True) or ""
                rows = [re.split(r"\s{2,}", ln.strip()) for ln in text.splitlines() if ln.strip()]
                tables = [rows] if rows else []
            for t in tables:
                ws = all_ws or wb.create_sheet(f"Page {i}"[:31] if f"Page {i}" not in wb.sheetnames else f"Page {i}.{found}"[:31])
                if all_ws is not None and ws.max_row > 1:
                    ws.append([])
                if all_ws is not None:
                    ws.append([f"Page {i}"])
                    ws.cell(ws.max_row, 1).font = Font(bold=True)
                for row in t:
                    ws.append([("" if c is None else str(c)) for c in row])
                found += 1
    if not wb.sheetnames:
        raise EngineError("No tables or text were found. If this is a scan, run OCR first.")
    for ws in wb.worksheets:
        for col in ws.columns:
            width = max((len(str(c.value)) for c in col if c.value is not None), default=8)
            ws.column_dimensions[col[0].column_letter].width = min(60, max(8, width + 2))
    dst = out / f"{src.stem}.xlsx"
    wb.save(dst)
    return [dst]


def op_pdf_to_pptx(files: list[Path], out: Path, o: dict) -> list[Path]:
    src = _want(files, {"pdf"}, "a PDF")
    return [_office(src, out, TO_FILTER["pptx"], infilter="impress_pdf_import")]


def _gs_pdf(src: Path, dst: Path, extra: list[str]) -> None:
    _run(["gs", "-q", "-dNOPAUSE", "-dBATCH", "-dSAFER", "-sDEVICE=pdfwrite", "-dCompatibilityLevel=1.6", *extra, f"-sOutputFile={dst}", str(src)])


def op_compress(files: list[Path], out: Path, o: dict) -> list[Path]:
    src = _want(files, {"pdf"}, "a PDF")
    level = (o.get("level") or "recommended").lower()
    preset, dpi = {
        "extreme": ("/screen", 72),
        "strong": ("/screen", 96),
        "recommended": ("/ebook", 150),
        "balanced": ("/ebook", 150),
        "less": ("/printer", 220),
        "light": ("/printer", 300),
    }.get(level, ("/ebook", 150))
    gs_out = out / "gs.pdf"
    extra = [
        f"-dPDFSETTINGS={preset}",
        "-dDetectDuplicateImages=true",
        "-dCompressFonts=true",
        "-dSubsetFonts=true",
        "-dDownsampleColorImages=true",
        "-dDownsampleGrayImages=true",
        "-dDownsampleMonoImages=true",
        f"-dColorImageResolution={dpi}",
        f"-dGrayImageResolution={dpi}",
        f"-dMonoImageResolution={max(dpi * 2, 300)}",
    ]
    if str(o.get("grayscale", "false")).lower() == "true":
        extra += ["-sColorConversionStrategy=Gray", "-dProcessColorModel=/DeviceGray"]
    candidates = [src]
    try:
        _gs_pdf(src, gs_out, extra)
        candidates.append(gs_out)
    except EngineError:
        pass
    best = min(candidates, key=lambda p: p.stat().st_size)
    final = out / f"{src.stem}_compressed.pdf"
    linear = ["--linearize"] if str(o.get("linearize", "false")).lower() == "true" else []
    _run(["qpdf", *linear, "--object-streams=generate", "--compress-streams=y", "--recompress-flate", str(best), str(final)], ok=(0, 3))
    if final.stat().st_size > src.stat().st_size and not linear:
        shutil.copyfile(src, final)  # never hand back a bigger file
    return [final]


def op_grayscale(files: list[Path], out: Path, o: dict) -> list[Path]:
    src = _want(files, {"pdf"}, "a PDF")
    dst = out / f"{src.stem}_grayscale.pdf"
    _gs_pdf(src, dst, ["-sColorConversionStrategy=Gray", "-dProcessColorModel=/DeviceGray", "-dOverrideICC"])
    return [dst]


def op_linearize(files: list[Path], out: Path, o: dict) -> list[Path]:
    src = _want(files, {"pdf"}, "a PDF")
    dst = out / f"{src.stem}_web.pdf"
    _run(["qpdf", "--linearize", "--object-streams=generate", "--compress-streams=y", "--recompress-flate", str(src), str(dst)], ok=(0, 3))
    return [dst]


def op_repair(files: list[Path], out: Path, o: dict) -> list[Path]:
    src = _want(files, {"pdf"}, "a PDF")
    dst = out / f"{src.stem}_repaired.pdf"
    try:
        _run(["qpdf", str(src), str(dst)], ok=(0, 3))
    except EngineError:
        _gs_pdf(src, dst, [])  # Ghostscript rebuilds what qpdf cannot read
    if not dst.exists() or dst.stat().st_size == 0:
        raise EngineError("This PDF is too damaged to repair.")
    return [dst]


def _ocrmypdf(args: list[str]) -> None:
    # 0 ok, 6 = already has text (prior OCR), 10 = PDF/A conversion fell back.
    _run(["ocrmypdf", "--jobs", str(OCR_JOBS), *args], ok=(0, 6, 10))


def _langs(o: dict) -> str:
    want = [x for x in re.split(r"[^a-z_]+", (o.get("languages") or "eng").lower()) if x]
    ok = [x for x in want if x in OCR_LANGS] or ["eng"]
    return "+".join(dict.fromkeys(ok))


def op_ocr(files: list[Path], out: Path, o: dict) -> list[Path]:
    src = _want(files, {"pdf", "jpg", "jpeg", "png", "tif", "tiff", "bmp"}, "a PDF or a picture")
    dst = out / f"{src.stem}_searchable.pdf"
    mode = (o.get("mode") or "skip").lower()
    args = ["-l", _langs(o), "--output-type", "pdf", "--rotate-pages", "--deskew"]
    args += {"force": ["--force-ocr"], "redo": ["--redo-ocr"]}.get(mode, ["--skip-text"])
    if _ext(src) != "pdf":
        args += ["--image-dpi", "300"]
    sidecar = out / f"{src.stem}.txt"
    if str(o.get("text", "false")).lower() == "true":
        args += ["--sidecar", str(sidecar)]
    if mode == "redo":
        args.remove("--deskew")  # not allowed with --redo-ocr
    _ocrmypdf([*args, str(src), str(dst)])
    return [dst] + ([sidecar] if sidecar.exists() and sidecar.stat().st_size > 0 else [])


def op_pdfa(files: list[Path], out: Path, o: dict) -> list[Path]:
    src = _want(files, {"pdf"}, "a PDF")
    level = o.get("level") if o.get("level") in {"1", "2", "3"} else "2"
    dst = out / f"{src.stem}_PDFA.pdf"
    # --skip-text keeps the text that is there; scanned pages also get OCR.
    _ocrmypdf(["-l", _langs(o), "--skip-text", "--output-type", f"pdfa-{level}", str(src), str(dst)])
    return [dst]


def op_html_to_pdf(files: list[Path], out: Path, o: dict) -> list[Path]:
    from weasyprint import CSS, HTML, default_url_fetcher

    src = _want(files, {"html", "htm"}, "an HTML file")

    def no_network(url: str, timeout: int = 10, ssl_context=None):
        # Only inline data: resources — the server never fetches the web for a student file.
        if url.startswith("data:"):
            return default_url_fetcher(url, timeout=timeout, ssl_context=ssl_context)
        raise ValueError("external resources are not loaded")

    size = {"a4": "A4", "letter": "Letter", "legal": "Legal", "a5": "A5"}.get((o.get("size") or "a4").lower(), "A4")
    dst = out / f"{src.stem}.pdf"
    HTML(filename=str(src), url_fetcher=no_network).write_pdf(str(dst), stylesheets=[CSS(string=f"@page {{ size: {size}; margin: 16mm }}")])
    return [dst]


OPS: dict[str, Callable[[list[Path], Path, dict], list[Path]]] = {
    "office-to-pdf": op_office_to_pdf,
    "office-convert": op_office_convert,
    "pdf-to-word": op_pdf_to_word,
    "pdf-to-excel": op_pdf_to_excel,
    "pdf-to-pptx": op_pdf_to_pptx,
    "compress": op_compress,
    "grayscale": op_grayscale,
    "linearize": op_linearize,
    "repair": op_repair,
    "ocr": op_ocr,
    "pdfa": op_pdfa,
    "html-to-pdf": op_html_to_pdf,
}


# ───────────────────────────── HTTP ─────────────────────────────

def _warm() -> None:
    """Start LibreOffice once so the first real job does not pay for its profile set-up."""

    def warm() -> None:
        try:
            d = Path(tempfile.mkdtemp(dir=WORK))
            (d / "warm.txt").write_text("PrepMaster")
            _office(d / "warm.txt", d, "pdf")
            shutil.rmtree(d, ignore_errors=True)
            log.info("LibreOffice is warm")
        except Exception as e:  # warm-up is best effort
            log.warning("warm-up failed: %s", e)

    threading.Thread(target=warm, daemon=True).start()


@asynccontextmanager
async def _lifespan(_: FastAPI):
    _warm()
    yield


app = FastAPI(title="PrepMaster PDF Engine", docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)



def _client_ip(req: Request) -> str:
    fwd = req.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() or (req.client.host if req.client else "?")


def _limited(ip: str) -> bool:
    now = time.monotonic()
    q = _hits.setdefault(ip, deque())
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= PER_MINUTE:
        return True
    q.append(now)
    if len(_hits) > 5000:  # forget idle addresses
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > 60]:
            _hits.pop(k, None)
    return False


def _safe_name(name: str | None, fallback: str) -> str:
    base = Path(name or fallback).name
    base = re.sub(r"[^\w.\- ()\[\]]+", "_", base).strip(" .") or fallback
    return base[:120]


@app.get("/", response_class=PlainTextResponse)
def root() -> str:
    return "PrepMaster PDF Engine is running. It is used by the PrepMaster app."


@app.get("/health")
def health() -> dict:
    return {"status": "UP", "version": VERSION, "ops": sorted(OPS), "keyed": bool(KEY)}


@app.post("/v1/{op}")
async def run_op(op: str, request: Request):
    started = time.monotonic()
    if not KEY:
        return JSONResponse({"error": "The engine key is not set on the server."}, 503)
    if not hmac.compare_digest(request.headers.get("x-api-key", ""), KEY):
        return JSONResponse({"error": "Wrong or missing key."}, 401)
    if op not in OPS:
        return JSONResponse({"error": f"Unknown operation '{op}'."}, 404)
    if _limited(_client_ip(request)):
        return JSONResponse({"error": "Too many requests. Wait a minute and try again."}, 429)
    length = int(request.headers.get("content-length") or 0)
    if length > MAX_BYTES + 1024 * 1024:
        return JSONResponse({"error": f"Files up to {MAX_BYTES // 1048576} MB at a time."}, 413)

    job = WORK / uuid.uuid4().hex
    inp, outp = job / "in", job / "out"
    inp.mkdir(parents=True)
    outp.mkdir()
    cleanup = BackgroundTask(shutil.rmtree, job, True)
    try:
        form = await request.form(max_files=MAX_FILES, max_fields=40)
        uploads = [v for k, v in form.multi_items() if k == "file" and isinstance(v, UploadFile)]
        opts = {k: str(v)[:500] for k, v in form.multi_items() if not isinstance(v, UploadFile)}
        if not uploads:
            raise EngineError("No file was sent.", 400)
        total = 0
        paths: list[Path] = []
        for i, up in enumerate(uploads):
            p = inp / f"{i:02d}_{_safe_name(up.filename, f'file{i}')}"
            with p.open("wb") as fh:
                while chunk := await up.read(1024 * 1024):
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise EngineError(f"Files up to {MAX_BYTES // 1048576} MB at a time.", 413)
                    fh.write(chunk)
            # Give the tools the student's own file name back (without the order prefix).
            clean = inp / _safe_name(up.filename, f"file{i}")
            if not clean.exists():
                p.rename(clean)
                p = clean
            paths.append(p)
        async with _jobs:
            results = await asyncio.wait_for(asyncio.to_thread(OPS[op], paths, outp, opts), timeout=JOB_TIMEOUT + 30)
        results = [r for r in results if r.exists() and r.stat().st_size > 0]
        if not results:
            raise EngineError("Nothing came out of this file.")
        log.info("op=%s files=%d in=%dKB out=%dKB %.1fs", op, len(paths), total // 1024, sum(r.stat().st_size for r in results) // 1024, time.monotonic() - started)
        if len(results) == 1:
            r = results[0]
            return FileResponse(r, filename=r.name, background=cleanup, headers={"Cache-Control": "no-store"})
        zpath = job / "results.zip"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for r in results:
                z.write(r, r.name)
        return FileResponse(zpath, filename="results.zip", media_type="application/zip", background=cleanup, headers={"Cache-Control": "no-store"})
    except EngineError as e:
        shutil.rmtree(job, ignore_errors=True)
        log.info("op=%s refused (%s) %.1fs", op, e.status, time.monotonic() - started)
        return JSONResponse({"error": e.message}, e.status)
    except asyncio.TimeoutError:
        shutil.rmtree(job, ignore_errors=True)
        return JSONResponse({"error": "The file took too long to process. Try a smaller file."}, 504)
    except Exception:  # never leak internals to the client
        shutil.rmtree(job, ignore_errors=True)
        log.exception("op=%s crashed", op)
        return JSONResponse({"error": "The engine hit an unexpected problem with this file."}, 500)


