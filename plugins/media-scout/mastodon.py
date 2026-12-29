"""Anonymous, fixed-origin extraction for direct mastodon.social public statuses."""
import hashlib
from html.parser import HTMLParser
import json
import re
import time

from . import public_video
from .local_preview import Blocked, MAX_INPUT
from .sources import MASTODON_STATUS

_CDN = re.compile(r'https://files\.mastodon\.social/media_attachments/files/'
                  r'((?:[0-9]{3}/){2,8})original/[a-f0-9]{6,64}\.(mp4|jpe?g|png)\Z', re.ASCII)


class _Caption(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ('style', 'script'):
            self.hidden += 1
        elif not self.hidden and tag in ('p', 'br', 'div', 'li'):
            self.parts.append(' ')

    def handle_endtag(self, tag):
        if tag in ('style', 'script'):
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in ('p', 'div', 'li'):
            self.parts.append(' ')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def fetch(url, authorized):
    match = MASTODON_STATUS.fullmatch(url)
    if not match or not authorized():
        raise Blocked('mastodon_source_not_authorized')
    author, status_id = match.groups()
    deadline = time.monotonic() + 25
    raw = public_video.request(f'https://mastodon.social/api/v1/statuses/{status_id}',
                               media_types={b'application/json'}, limit=65536,
                               deadline=deadline, error_scope='mastodon_status')
    try:
        status = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise Blocked('mastodon_invalid_status') from exc
    if not isinstance(status, dict) or not isinstance(status.get('account'), dict):
        raise Blocked('mastodon_invalid_status')
    account = status['account'].get('acct')
    if (status.get('id') != status_id or status.get('url') != url.rstrip('/')
            or not isinstance(account, str) or account.casefold() != author.casefold()
            or status.get('reblog') is not None):
        raise Blocked('mastodon_source_mismatch')
    if status.get('visibility') != 'public':
        raise Blocked('mastodon_not_public')
    if status.get('sensitive') or status.get('spoiler_text'):
        raise Blocked('mastodon_sensitive_media_not_fetched')
    entries = status.get('media_attachments')
    if not isinstance(entries, list) or not 1 <= len(entries) <= 4 or not all(isinstance(a, dict) for a in entries):
        raise Blocked('mastodon_unsupported_attachments')
    types = [a.get('type') for a in entries]
    video = len(types) == 1 and types[0] in ('video', 'gifv')
    if not video and types != ['image'] * len(types):
        raise Blocked('mastodon_unsupported_attachments')
    validated = []
    for entry in entries:
        endpoint, ident = entry.get('url'), entry.get('id')
        parts = _CDN.fullmatch(endpoint) if isinstance(endpoint, str) else None
        if (not parts or (parts[2] == 'mp4') != video or not isinstance(ident, str)
                or not re.fullmatch(r'[1-9][0-9]{0,31}', ident) or entry.get('remote_url') is not None
                or parts[1].replace('/', '').lstrip('0') != ident):
            raise Blocked('mastodon_untrusted_attachment')
        validated.append((endpoint, ident, parts[2]))
    if (len({entry[0] for entry in validated}) != len(validated)
            or len({entry[1] for entry in validated}) != len(validated)):
        raise Blocked('mastodon_duplicate_attachment')
    caption = _Caption()
    content = status.get('content')
    if isinstance(content, str):
        caption.feed(content)
        caption.close()
    text = ' '.join(''.join(caption.parts).split())
    attachments, inputs = [], []
    remaining = MAX_INPUT
    for endpoint, ident, ext in validated:
        if not authorized():
            raise Blocked('mastodon_authorization_changed')
        mime = {'mp4': b'video/mp4', 'jpg': b'image/jpeg', 'jpeg': b'image/jpeg', 'png': b'image/png'}[ext]
        limit = remaining if video else min(remaining, 8 * 1024 * 1024)
        if limit <= 0:
            raise Blocked('mastodon_aggregate_input_limit')
        data = public_video.request(endpoint, media_types={mime}, limit=limit,
                                    deadline=deadline, error_scope='mastodon_attachment')
        remaining -= len(data)
        attachments.append({'id': ident, 'url': endpoint, 'sha256': hashlib.sha256(data).hexdigest()})
        inputs.append(data)
    if not authorized():
        raise Blocked('mastodon_authorization_changed')
    return video, inputs, dict(canonical_source_url=url.rstrip('/'), source_author=account,
                               creator_caption=text[:1200], creator_caption_truncated=len(text) > 1200,
                               attachments=attachments)
