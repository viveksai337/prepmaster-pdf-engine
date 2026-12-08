# PrepMaster PDF Engine — the online engine of the All-in-One File Tools.
# Runs on Render (free web service, Docker; see render.yaml) or a Hugging Face
# Docker Space. Listens on $PORT (Render) or 7860 (Hugging Face).
#
# The app works on the phone first; it sends a file here only when the
# student allows online processing and the job needs desktop tools:
#   LibreOffice  Word/Excel/PowerPoint -> PDF with the real layout, DOC<->DOCX,
#                XLS<->XLSX, PPT<->PPTX, PDF -> PowerPoint
#   pdf2docx     PDF -> editable Word        pdfplumber  PDF tables -> Excel
#   Ghostscript  compression, grayscale      qpdf        repair, Fast Web View
#   OCRmyPDF     searchable PDF and PDF/A (Tesseract, Indian languages too)
#   WeasyPrint   HTML -> PDF with CSS
#
# Secret environment variable:
#   PM_ENGINE_KEY   the key the app sends in X-API-Key
#                   (SECURITY_CUSTOMGLOBALAPIKEY is read too, if already set)
# Small machines (Render free, 512 MB): PM_JOBS=1 PM_OCR_JOBS=1 PM_MAX_MB=50

# Debian 13 (trixie): Ghostscript 10.05. Bookworm's Ghostscript 10.0.0 has the
# text-corrupting regression that OCRmyPDF refuses (--skip-text / --redo-ocr).
FROM python:3.12-slim-trixie

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    OMP_THREAD_LIMIT=1

RUN apt-get update && apt-get install -y --no-install-recommends \
      libreoffice-writer-nogui libreoffice-calc-nogui libreoffice-impress-nogui libreoffice-draw-nogui \
      ghostscript qpdf pngquant unpaper \
      tesseract-ocr tesseract-ocr-osd tesseract-ocr-eng \
      tesseract-ocr-hin tesseract-ocr-tel tesseract-ocr-tam tesseract-ocr-kan tesseract-ocr-mal \
      tesseract-ocr-ben tesseract-ocr-guj tesseract-ocr-mar tesseract-ocr-pan tesseract-ocr-urd \
      tesseract-ocr-ori tesseract-ocr-san tesseract-ocr-chi-sim tesseract-ocr-jpn tesseract-ocr-kor \
      tesseract-ocr-fra tesseract-ocr-deu tesseract-ocr-spa tesseract-ocr-ara \
      libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 \
      fonts-noto-core fonts-noto-cjk fonts-liberation2 fonts-crosextra-carlito fonts-crosextra-caladea \
      fonts-dejavu-core fonts-freefont-ttf \
    && rm -rf /var/lib/apt/lists/* /usr/share/doc /usr/share/man \
    && echo "ghostscript $(gs --version)" && tesseract --version | head -1

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

# Hugging Face runs the container as user 1000.
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    PM_WORK=/tmp
WORKDIR /home/user/app
COPY --chown=user app.py .

EXPOSE 7860
CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-7860} --workers 1 --timeout-keep-alive 75"]
