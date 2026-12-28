"""Opt-in retrieval for a direct, anonymous public HTTPS PNG or JPEG."""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from . import public_video
from .local_images import JPEG, MAX_INPUT, PNG
from .local_preview import Blocked
from .sources import Source, parse_web_identity

INVALID_PUBLIC_IMAGE_HEADER = 'invalid_public_image_header'
_IMAGE_PATH = re.compile(r'/(?:[A-Za-z0-9_.~-]+/)*[A-Za-z0-9_.~-]+\.(png|jpe?g)', re.ASCII | re.IGNORECASE)


def _admit_path(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.query or parts.fragment:
        return None
    match = _IMAGE_PATH.fullmatch(parts.path)
    return match.group(1).lower() if match else None


def identity(url: str) -> Source | None:
    """Return a canonical web Source for a direct anonymous PNG/JPEG URL, or None."""
    if not isinstance(url, str) or '?' in url or '#' in url:
        return None
    parsed = parse_web_identity(url)
    if not parsed or parsed.platform != 'web':
        return None
    if not _admit_path(parsed.canonical_url):
        return None
    return parse_web_identity(parsed.canonical_url)


def retrieve(source: Source, authorized) -> bytes:
    """Fetch bounded PNG or JPEG bytes in memory for a re-admitted image Source."""
    if not isinstance(source, Source):
        raise Blocked('invalid_image_url')
    admitted = identity(source.canonical_url)
    if admitted is None or admitted != source:
        raise Blocked('invalid_image_url')
    ext = _admit_path(admitted.canonical_url)
    if ext == 'png':
        media_types = {b'image/png'}
        signature = PNG
    elif ext in {'jpg', 'jpeg'}:
        media_types = {b'image/jpeg'}
        signature = JPEG
    else:
        raise Blocked('invalid_image_url')
    if not callable(authorized) or not authorized():
        raise Blocked('public_acquisition_disabled')
    data = public_video.request(
        admitted.canonical_url,
        media_types=media_types,
        limit=MAX_INPUT,
        error_scope='image',
    )
    if not authorized():
        raise Blocked('public_acquisition_disabled')
    if type(data) is not bytes or not 0 < len(data) <= MAX_INPUT:
        raise Blocked('public_image_input_limit')
    if not data.startswith(signature):
        raise Blocked(INVALID_PUBLIC_IMAGE_HEADER)
    return data
