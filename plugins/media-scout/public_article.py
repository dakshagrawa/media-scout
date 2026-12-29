"""Bounded static HTML evidence, without executing or rendering the document."""
from html.parser import HTMLParser
from posixpath import splitext
import re
from urllib.parse import urljoin, urlsplit

from .local_preview import Blocked
from .sources import parse_web_identity

MAX_HTML = 512 * 1024
MAX_CHARS = 3000
MAX_RESULT = 16384
VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr'}
EXCLUDED = {'script', 'style', 'noscript', 'template', 'nav', 'aside', 'footer', 'form', 'iframe', 'svg', 'object', 'canvas'}
BLOCKS = {'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'li', 'pre', 'blockquote', 'br', 'hr', 'section', 'article', 'main', 'div', 'tr'}
HIDDEN_STYLE = re.compile(r'(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b', re.I)


def identity(url):
    source = parse_web_identity(url)
    if source is None or source.platform != 'web':
        return None
    parts = urlsplit(source.canonical_url)
    if parts.query or splitext(parts.path.rstrip('/'))[1].lower() not in ('', '.html', '.htm'):
        return None
    return source


class ArticleParser(HTMLParser):
    def __init__(self, url):
        super().__init__(convert_charrefs=True)
        self.url = url
        self.stack = []
        self.title = ''
        self.has_body = False
        self.text = {region: '' for region in ('body', 'main', 'article', 'fragment')}
        self.links = {region: [] for region in self.text}
        self.truncated = set()
        self.tags = 0

    def _regions(self):
        opened = {tag for tag, _ in self.stack}
        if 'body' in opened:
            return [name for name in ('body', 'main', 'article') if name in opened]
        if not self.has_body and 'head' not in opened and opened & {'pre', 'main', 'article'}:
            return ['fragment']
        return []

    def _add(self, chars):
        for region in self._regions():
            room = MAX_CHARS - len(self.text[region])
            self.text[region] += chars[:room]
            if len(chars) > room:
                self.truncated.add(region)

    def handle_starttag(self, tag, attrs):
        self.tags += 1
        if tag == 'body':
            self.has_body = True
        if self.tags > 16000 or len(self.stack) >= 128:
            raise Blocked('article_structure_limit')
        attrs = dict(attrs)
        hidden = (bool(self.stack and self.stack[-1][1]) or tag in EXCLUDED
                  or (tag == 'header' and not any(t in ('main', 'article') for t, _ in self.stack)) or 'hidden' in attrs
                  or (attrs.get('aria-hidden') or '').lower() == 'true'
                  or HIDDEN_STYLE.search(attrs.get('style') or '') is not None)
        if not hidden:
            if tag in BLOCKS:
                self._add('\n')
            raw_link = attrs.get('href')
            if tag == 'a' and raw_link and len(raw_link) <= 256:
                try:
                    resolved = parse_web_identity(urljoin(self.url, raw_link))
                except ValueError:
                    resolved = None
                if resolved and not urlsplit(resolved.canonical_url).query and len(resolved.canonical_url) <= 256:
                    for region in self._regions():
                        links = self.links[region]
                        if len(links) < 8 and resolved.canonical_url not in links:
                            links.append(resolved.canonical_url)
        if tag not in VOID:
            self.stack.append((tag, hidden))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                if tag in BLOCKS and not self.stack[-1][1]:
                    self._add('\n')
                del self.stack[index:]
                return

    def handle_data(self, data):
        if not self.stack or self.stack[-1][1]:
            return
        chars = re.sub(r'\s+', ' ', ''.join(c for c in data if c.isspace() or c.isprintable()))
        if self.stack[-1][0] == 'title':
            self.title = (self.title + chars)[:128]
        else:
            self._add(chars)

    def result(self):
        for region in (('article', 'main', 'body') if self.has_body else ('fragment',)):
            text = '\n'.join(x.strip() for x in self.text[region].splitlines() if x.strip())
            if text:
                return {'title': self.title.strip(), 'text': text, 'links': self.links[region],
                        'region': region, 'truncated': region in self.truncated, 'unverified_text': True}
        raise Blocked('no_readable_article_text')


def retrieve(source_url):
    from .public_video import request

    source = identity(source_url)
    if not source:
        raise Blocked('public_article_url_required')
    data = request(source.canonical_url, media_types={b'text/html'}, limit=MAX_HTML, error_scope='article')
    parser = ArticleParser(source.canonical_url)
    try:
        parser.feed(data.decode('utf-8-sig'))
        parser.close()
    except (UnicodeError, AssertionError) as exc:
        raise Blocked('unsupported_article_encoding_or_markup') from exc
    return data, parser.result(), source.canonical_url
