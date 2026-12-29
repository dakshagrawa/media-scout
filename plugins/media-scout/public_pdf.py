"""Bounded text-layer evidence from an anonymous, receipt-bound PDF."""
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urlsplit

from . import local_preview
from .sources import parse_web_identity

BINARY = Path('/usr/bin/pdftotext')
MAX_PDF = 4 * 1024 * 1024
MAX_RAW_TEXT = 96 * 1024
MAX_RESULT = 16384
PAGES = 3
PAGE_CHARS = 1200


def identity(url):
    source = parse_web_identity(url)
    if source and source.platform == 'pdf_link' and not urlsplit(source.canonical_url).query:
        return source
    return None


def available():
    return BINARY.is_file() and (local_preview.BIN / 'bwrap').is_file()


def retrieve(source, authorized):
    from .public_video import request

    if not available():
        raise local_preview.Blocked('local_pdf_decoder_unavailable')
    if not local_preview.DECODER_SLOT.acquire(blocking=False):
        raise local_preview.Blocked('local_decoder_busy')
    try:
        if not authorized():
            raise local_preview.Blocked('public_acquisition_disabled')
        data = request(source.canonical_url, media_types={b'application/pdf'}, limit=MAX_PDF, error_scope='pdf')
        if not re.match(rb'%PDF-[12]\.[0-9](?:\r|\n)', data):
            raise local_preview.Blocked('invalid_pdf_header')
        if not authorized():
            raise local_preview.Blocked('public_acquisition_disabled')
        with tempfile.TemporaryFile() as snapshot:
            snapshot.write(data)
            raw = local_preview._run_isolated([str(BINARY), '-f', '1', '-l', str(PAGES),
                                               '-enc', 'UTF-8', '-eol', 'unix', '-', '-'],
                                               snapshot, time.monotonic() + 6, MAX_RAW_TEXT)
        if not raw.endswith(b'\f'):
            raise local_preview.Blocked('no_readable_pdf_text')
        try:
            split = raw[:-1].decode('utf-8').split('\f')
        except UnicodeError as exc:
            raise local_preview.Blocked('invalid_pdf_text_encoding') from exc
        if len(split) > PAGES:
            raise local_preview.Blocked('invalid_pdf_page_boundaries')
        pages = []
        for number, text in enumerate(split, 1):
            clean = '\n'.join(line for s in text.split('\n')
                              if (line := ''.join(c for c in s if c.isprintable() or c == '\t').strip()))
            pages.append({'page': number, 'text': clean[:PAGE_CHARS], 'truncated': len(clean) > PAGE_CHARS})
        if not any(page['text'] for page in pages):
            raise local_preview.Blocked('no_readable_pdf_text')
        return data, {'unverified_text': True, 'pages': pages}
    finally:
        local_preview.DECODER_SLOT.release()
