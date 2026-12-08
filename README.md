# PrepMaster PDF Engine

The online engine of the **All-in-One File Tools** in the PrepMaster app. The app
works on the phone first and sends a file here only when the student allows online
processing and the job needs desktop-grade tools:

| Operation (`POST /v1/<op>`) | What it does | Fields |
|---|---|---|
| `office-to-pdf` | Word / Excel / PowerPoint / text → PDF with the real layout (LibreOffice) | — |
| `office-convert` | DOC↔DOCX, XLS↔XLSX, PPT↔PPTX, ODF (LibreOffice) | `to` = docx, doc, odt, rtf, xlsx, xls, ods, pptx, ppt, odp |
| `pdf-to-word` | PDF → editable Word keeping the layout (pdf2docx) | `pages` e.g. `2-5` |
| `pdf-to-excel` | PDF tables → Excel (pdfplumber) | `oneSheet` true/false |
| `pdf-to-pptx` | PDF → PowerPoint with editable text (LibreOffice) | — |
| `compress` | Ghostscript + qpdf compression; never returns a bigger file | `level` = extreme, recommended, less; `grayscale`; `linearize` |
| `grayscale` | Colour → gray, text stays selectable | — |
| `linearize` | Fast Web View | — |
| `repair` | qpdf, then Ghostscript | — |
| `ocr` | Searchable PDF (OCRmyPDF + Tesseract) | `languages` e.g. `tel+eng`; `mode` = skip, force, redo; `text` |
| `pdfa` | PDF/A-1/2/3 keeping the text | `level` = 1, 2, 3 |
| `html-to-pdf` | HTML → PDF with its CSS (no web resources are fetched) | `size` = A4, Letter, Legal, A5 |

* Files go in the multipart field `file` (repeat it for several files).
* Every request needs the header `X-API-Key`. `GET /health` needs no key.
* One result comes back as the file; several come back as `results.zip`.
* Errors come back as JSON `{"error": "…"}` with a plain sentence for the student.
* Files are kept only in a private temporary folder for that one request and deleted
  as soon as the answer has been sent. Only the operation name, sizes and time are logged.
* Limits on the free Render plan (`render.yaml`): 50 MB per request, 20 files,
  20 requests per minute per address, 5 minutes per job, one job at a time.

OCR languages: English, Hindi, Telugu, Tamil, Kannada, Malayalam, Bengali, Gujarati,
Marathi, Punjabi, Urdu, Odia, Sanskrit, Chinese (simplified), Japanese, Korean, French,
German, Spanish, Arabic.

## Hosting

It runs as a **free Render web service** (Docker, Singapore region) built from this
repository's `Dockerfile`; `render.yaml` holds the settings. The free service sleeps
after 15 minutes without requests; the app wakes it through `GET /health` and says
"Starting the online engine…" while it starts (about a minute).

Environment variables (Render → the service → **Environment**):

| Name | Value |
|---|---|
| `PM_ENGINE_KEY` | the engine key from the PrepMaster owner notes (never commit it) |
| `PM_JOBS` / `PM_OCR_JOBS` | `1` (512 MB RAM on the free plan) |
| `PM_MAX_MB` | `50` |
| `PM_PER_MINUTE` | `20` |

The same image also runs anywhere Docker runs (`PORT` sets the port, default 7860).

## Tests

```
pip install -r requirements.txt pytest httpx
pytest test_app.py
```

## Licence

This server's own code (`app.py`) is AGPL-3.0, because it uses PyMuPDF (through
pdf2docx) and Ghostscript, which are AGPL. Its source is these public files.
LibreOffice (MPL-2.0), qpdf (Apache-2.0), OCRmyPDF (MPL-2.0), Tesseract
(Apache-2.0), pdfplumber (MIT) and WeasyPrint (BSD) keep their own licences.
