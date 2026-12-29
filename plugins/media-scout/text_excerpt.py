"""Display-only text from exact cached public article or PDF evidence."""
import re
import unicodedata

from . import local_preview

LIMIT = 720


def render(db, root, owner, origin, media, receipt, digest, kind, page):
    if kind == 'article' and page is not None:
        return {'status': 'blocked', 'reason': 'article_excerpt_does_not_take_page'}
    if kind == 'pdf' and page is None:
        return {'status': 'blocked', 'reason': 'pdf_excerpt_requires_page'}
    if kind not in {'article', 'pdf'}:
        return {'status': 'blocked', 'reason': 'article_excerpt_not_available'}
    record = local_preview.verified_link(db, root, owner, origin, media, receipt, digest,
                                         public_only=True, article_text=kind == 'article', pdf_page=page)
    if record.get('sampled') is False:
        return {'status': 'blocked', 'reason': 'pdf_page_not_sampled'}
    text = record['text']
    if not text:
        return {'status': 'blocked', 'reason': 'no_readable_text_on_sampled_page'}
    # Exact original evidence stays in the bundle. Remove formatting, link and
    # mention punctuation from the bounded display projection.
    without_urls = re.sub(r'(?i)(?:https?://|www\.)\S+', ' ', unicodedata.normalize('NFKC', text))
    line = ' '.join(''.join(c if c in ',!?;' or unicodedata.category(c)[0] in 'LMN' else ' '
                            for c in without_urls).split())
    if not line:
        return {'status': 'blocked', 'reason': 'excerpt_has_no_displayable_text'}
    shortened = len(line) > LIMIT
    return dict(status='partial', receipt_id=receipt, extraction_sha256=digest, method=record['method'],
                trust='unverified_source_text', excerpt=line[:LIMIT].rstrip(), display_modified=line != text or shortened,
                truncated=record['truncated'] or shortened, delivery='native_command_reply_unverified',
                **({'page': page} if page is not None else {}))


def arguments(raw, *, allow_page):
    parts = raw.split(' ')
    if len(parts) == 2:
        return parts[0], parts[1], None
    if allow_page and len(parts) == 3 and parts[2] in ('1', '2', '3'):
        return parts[0], parts[1], int(parts[2])
    return '', '', None
