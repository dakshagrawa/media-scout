"""Opt-in retrieval for a direct, public HTTPS MP4; no redirects or accounts."""
from ipaddress import IPv4Address
import re
import subprocess
import time
from urllib.parse import urlsplit

from .local_preview import Blocked, MAX_INPUT, run_bounded
from .sources import parse_web_identity


def fetch(url):
    parsed = parse_web_identity(url)
    if not parsed or parsed.platform != 'web':
        raise Blocked('direct_public_mp4_required')
    parts = urlsplit(parsed.canonical_url)
    if (parts.query or not re.fullmatch(r'/(?:[A-Za-z0-9_.~-]+/)*[A-Za-z0-9_.~-]+\.mp4', parts.path, re.I)):
        raise Blocked('direct_public_mp4_required')
    return request(parsed.canonical_url, media_types={b'video/mp4'}, limit=MAX_INPUT)


def request(url, *, media_types, limit, deadline=None, error_scope='video'):
    """Bound a single anonymous public HTTPS GET. No redirects are followed."""
    if error_scope == 'repo_overlap':
        # Fixed server-side REST path and parameters only. Do not broaden
        # ordinary receipt URL admission to support this request shape.
        if not re.fullmatch(r'https://api\.github\.com/repos/[A-Za-z0-9][A-Za-z0-9-]{0,38}/'
                            r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}/issues\?state=open&sort=updated&per_page=12', url):
            raise Blocked('invalid_repo_overlap_url')
    else:
        parsed = parse_web_identity(url)
        if not parsed or parsed.canonical_url != url:
            raise Blocked(f'invalid_{error_scope}_url')
    host = urlsplit(url).hostname
    deadline = min(time.monotonic() + 20, deadline) if deadline is not None else time.monotonic() + 20
    if time.monotonic() >= deadline:
        raise Blocked(f'{error_scope}_fetch_timeout')
    try:
        addresses = run_bounded(['/usr/bin/getent', 'ahostsv4', host], subprocess.DEVNULL,
                                min(deadline, time.monotonic() + 5), 8192, error_prefix=f'{error_scope}_dns')
    except FileNotFoundError as exc:
        raise Blocked(f'{error_scope}_resolver_unavailable') from exc
    ips = set()
    try:
        for line in addresses.decode('ascii').splitlines():
            ip = IPv4Address(line.split()[0])
            if not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise Blocked(f'non_public_{error_scope}_address')
            ips.add(ip)
    except Blocked:
        raise
    except (IndexError, ValueError) as exc:
        raise Blocked(f'invalid_{error_scope}_dns_response') from exc
    if not ips:
        raise Blocked(f'public_{error_scope}_address_unavailable')
    # The HTTP client must never independently resolve the host or use an inherited
    # proxy, config, cookie jar, netrc or credentials. TLS still verifies the hostname.
    command = ['/usr/bin/curl', '-q', '--silent', '--globoff', '--noproxy', '*',
               '--proto', '=https', '--http1.1', '--connect-timeout', '5', '--max-time', '15',
               '--max-filesize', str(limit), '--resolve', f'{host}:443:{min(ips)}',
               '--write-out', '\n%{http_code}\n%{content_type}', '--url', url]
    try:
        output = run_bounded(command, subprocess.DEVNULL, deadline, limit + 512, error_prefix=f'{error_scope}_fetch')
    except FileNotFoundError as exc:
        raise Blocked(f'{error_scope}_http_client_unavailable') from exc
    try:
        data, status, media_type = output.rsplit(b'\n', 2)
    except ValueError as exc:
        raise Blocked(f'invalid_{error_scope}_http_response') from exc
    if status in {b'301', b'302', b'303', b'307', b'308'}:
        raise Blocked(f'{error_scope}_redirect_not_followed')
    if status in {b'401', b'403'}:
        raise Blocked(f'{error_scope}_access_denied')
    if status in {b'404', b'410'}:
        raise Blocked(f'{error_scope}_not_found')
    if status == b'429':
        raise Blocked(f'{error_scope}_rate_limited')
    if status != b'200' or media_type.split(b';', 1)[0].strip().lower() not in media_types:
        raise Blocked('not_direct_mp4_response' if error_scope == 'video' else f'{error_scope}_unexpected_response')
    if not 0 < len(data) <= limit:
        raise Blocked(f'public_{error_scope}_input_limit')
    return data
