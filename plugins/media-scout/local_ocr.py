"""Offline English OCR for a PNG already decoded by the trusted sandbox.

This is a primitive only: it does not obtain, decode, or authenticate media.
"""
import hashlib
from pathlib import Path
import tempfile
import time

from . import local_preview

TESSERACT = Path('/usr/bin/tesseract')
TESSDATA = Path('/usr/share/tesseract-ocr/5/tessdata')
BWRAP = Path('/usr/bin/bwrap')
MAX_PNG = 768 * 1024
MAX_TEXT = 32 * 1024
TIMEOUT = 3
PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'


def _available():
    return (TESSERACT.is_file() and BWRAP.is_file()
            and (TESSDATA / 'eng.traineddata').is_file())


def revision():
    """Digest the provisioned executable and language data, not caller input."""
    if not _available():
        return None
    digest = hashlib.sha256(b'media-scout-tesseract-eng-v1\0')
    try:
        for path in (TESSERACT, TESSDATA / 'eng.traineddata'):
            with path.open('rb') as file:
                size = path.stat().st_size
                if not 0 < size <= 32 * 1024 * 1024:
                    return None
                digest.update(size.to_bytes(8, 'big'))
                remaining = size
                while remaining:
                    chunk = file.read(min(remaining, 262144))
                    if not chunk:
                        return None
                    digest.update(chunk)
                    remaining -= len(chunk)
                if file.read(1):
                    return None
    except OSError:
        return None
    return digest.hexdigest()[:24]


def recognize(png):
    """Return status and text; never accept a caller-selected binary or options."""
    if not isinstance(png, bytes) or not png.startswith(PNG_SIGNATURE) or len(png) > MAX_PNG:
        return {'status': 'invalid_input', 'text': ''}
    if not _available():
        return {'status': 'unavailable', 'text': ''}
    try:
        with tempfile.TemporaryFile() as snapshot:
            snapshot.write(png)
            raw = local_preview._run_isolated(
                [str(TESSERACT), 'stdin', 'stdout', '--tessdata-dir', str(TESSDATA), '-l', 'eng'],
                snapshot, time.monotonic() + TIMEOUT, MAX_TEXT)
        text = raw.decode('utf-8').strip()
        return {'status': 'text_available' if text else 'no_text', 'text': text}
    except local_preview.Blocked as exc:
        reason = str(exc)
        status = {'decode_timeout': 'timeout', 'decode_output_limit': 'output_limit'}.get(reason, 'failed')
        return {'status': status, 'text': ''}
    except (OSError, UnicodeError):
        return {'status': 'failed', 'text': ''}
