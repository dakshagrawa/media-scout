"""Bounded anonymous GitHub issue/PR overlap using local exact title matching."""
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time

from . import policy, public_video
from .local_preview import Blocked
from .retention import fingerprint, safe_file

MAX_ITEMS = 12
MAX_BODY = 512 * 1024
TTL = 900
REPO = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}')


def title_hash(title):
    return hashlib.sha256(' '.join(title.split()).casefold().encode('utf-8')).hexdigest()


def allowed_repository(repo, names):
    return (isinstance(repo, str) and REPO.fullmatch(repo) is not None
            and isinstance(names, list) and len(names) <= 8 and repo in names
            and all(isinstance(name, str) and REPO.fullmatch(name) for name in names)
            and len({name.casefold() for name in names}) == len(names))


def _decode_items(raw):
    if not isinstance(raw, str) or len(raw) > 2048:
        raise ValueError('oversized sample cache')
    items = json.loads(raw)
    if (not isinstance(items, list) or len(items) > MAX_ITEMS or not all(
            isinstance(x, list) and len(x) == 3 and isinstance(x[0], str) and policy.HEX.fullmatch(x[0])
            and type(x[1]) is int and 0 < x[1] < 10**10 and x[2] in ('issue', 'pull_request') for x in items)):
        raise ValueError('invalid sample cache')
    return items


def _project(repo, wanted, items, observed):
    matches = [dict(kind=kind, number=n, url=f'https://github.com/{repo}/{"pull" if kind == "pull_request" else "issues"}/{n}')
               for h, n, kind in items if h == wanted]
    return dict(status='possible_overlap' if matches else 'no_exact_match_in_sample', matches=matches,
                repository=repo, provenance='anonymous_github_open_items', coverage='first_page_exact_title_only',
                sampled=len(items), observed_at=observed, publication_authorized=False)


def cached_context(db, repo, wanted, *, trusted, read_allowlist):
    """Triage is read-only with respect to sampling; never start a fetch or refresh."""
    base = dict(scope='repositories', provenance='anonymous_github_open_items')
    if not trusted() or not allowed_repository(repo, read_allowlist()):
        return dict(status='forbidden', **base)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scout_repo_samples'").fetchone():
        return dict(status='not_sampled', **base)
    now = int(time.time())
    row = db.execute('SELECT items,started,expires,error FROM scout_repo_samples WHERE repo=?',
                     (repo,)).fetchone()
    if not row:
        return dict(status='not_sampled', **base)
    if row[0] is None:
        return dict(status='unavailable' if row[3] else 'pending', **base)
    if type(row[1]) is not int or type(row[2]) is not int:
        return dict(status='unavailable', **base)
    if not row[1] <= now < row[2] or row[2] != row[1] + TTL:
        return dict(status='stale', **base)
    try:
        return dict(scope='repositories', **_project(repo, wanted, _decode_items(row[0]), row[1]))
    except (ValueError, TypeError, RecursionError):
        return dict(status='unavailable', **base)


def _sample(repo):
    raw = public_video.request(f'https://api.github.com/repos/{repo}/issues?state=open&sort=updated&per_page=12',
                               media_types={b'application/json', b'application/vnd.github+json'},
                               limit=MAX_BODY, error_scope='repo_overlap')
    rows = json.loads(raw)
    if not isinstance(rows, list) or len(rows) > MAX_ITEMS:
        raise ValueError('unexpected GitHub list')
    items = []
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or row.get('state') != 'open' or type(row.get('number')) is not int
                or not 0 < row['number'] < 10**10 or row['number'] in seen
                or not policy._text(row.get('title'), 512)):
            raise ValueError('invalid GitHub row')
        number = row['number']
        pr = 'pull_request' in row
        url = f'https://github.com/{repo}/{"pull" if pr else "issues"}/{number}'
        if not isinstance(row.get('html_url'), str) or row['html_url'].casefold() != url.casefold():
            raise ValueError('GitHub row repo or type mismatch')
        seen.add(number)
        items.append([title_hash(row['title']), number, 'pull_request' if pr else 'issue'])
    return items


def lookup(db, root, owner, origin, args, current_policy, trusted, read_allowlist, owner_opt_out):
    repo, title = args.get('repository'), args.get('query')
    rid, digest = args.get('receipt_id'), args.get('evidence_sha256')
    if (not isinstance(repo, str) or not REPO.fullmatch(repo) or not policy._text(title, 160)
            or not isinstance(rid, str) or not re.fullmatch(r'[a-f0-9]{32}', rid)
            or not isinstance(digest, str) or not policy.HEX.fullmatch(digest)):
        return policy.blocked('exact_repository_title_and_evidence_required')
    if not trusted():
        return policy.blocked('trusted_origin_required')
    active = current_policy()
    if not active or active['revision'] != args.get('policy_revision') or 'repositories' not in active['context_scopes']:
        return policy.blocked('repository_scope_or_policy_not_current')
    if active.get('repo_issue_mode') == 'off':
        return policy.blocked('repository_issue_mode_off')

    def permitted():
        return allowed_repository(repo, read_allowlist())

    if not permitted():
        return policy.blocked('repository_not_allowed')
    receipt = db.execute('''SELECT media_id,source_text,platform,guild_id,parent_channel_id,chat_id,thread_id,session_key
                            FROM receipts WHERE owner_id=? AND receipt_id=?''', (owner, rid)).fetchone()
    if not receipt or receipt[2:] != origin or owner_opt_out(receipt[1]):
        return policy.blocked('repository_lookup_not_authorized_by_source')
    media = receipt[0]
    sql = 'SELECT evidence_hash,evidence_path,packet_version,claim_state,coverage FROM media WHERE media_id=?'
    item = db.execute(sql, (media,)).fetchone()
    if not item or item[0] != digest or item[3] != 'saved' or item[4] == 'blocked':
        return policy.blocked('evidence_revision_changed')

    def eligible():
        if not trusted() or not permitted() or current_policy() != active or db.execute(sql, (media,)).fetchone() != item:
            return False
        try:
            relative = Path(item[1]).relative_to(root).as_posix()
            return (re.fullmatch(r'[a-f0-9]{24}', media) is not None
                    and relative == f'evidence/{media}-{digest[:16]}.md'
                    and fingerprint(safe_file(root, relative))[1] == digest)
        except (OSError, ValueError):
            return False

    if not eligible():
        return policy.blocked('saved_evidence_unavailable_or_scope_revoked')
    now = int(time.time())
    try:
        db.execute('BEGIN IMMEDIATE')
        db.execute('''CREATE TABLE IF NOT EXISTS scout_repo_samples (repo TEXT PRIMARY KEY,
            started INTEGER NOT NULL, expires INTEGER NOT NULL, items TEXT, error TEXT)''')
        db.execute('DELETE FROM scout_repo_samples WHERE expires<=?', (now,))
        row = db.execute('SELECT items,error,started FROM scout_repo_samples WHERE repo=?', (repo,)).fetchone()
        if not row:
            if db.execute('SELECT COUNT(*) FROM scout_repo_samples').fetchone()[0] >= 8:
                return policy.blocked('repository_lookup_cache_budget')
            if db.execute('''SELECT 1 FROM scout_repo_samples WHERE items IS NULL AND error IS NULL
                             UNION SELECT 1 FROM scout_repo_samples WHERE error IN
                             ('repo_overlap_access_denied','repo_overlap_rate_limited') LIMIT 1''').fetchone():
                return policy.blocked('repository_lookup_busy_or_throttled')
            db.execute('INSERT INTO scout_repo_samples VALUES (?,?,?,NULL,NULL)', (repo, now, now + 30))
        db.commit()
    except sqlite3.Error:
        return policy.blocked('repository_lookup_storage_unavailable')
    finally:
        if db.in_transaction:
            db.rollback()
    cached = row is not None
    if not eligible():
        return policy.blocked('repository_lookup_revoked')
    if row:
        if row[1] or row[0] is None:
            return policy.blocked(row[1] or 'repository_lookup_busy_or_throttled')
        try:
            items, observed = _decode_items(row[0]), row[2]
        except (ValueError, TypeError, RecursionError):
            return policy.blocked('repository_lookup_storage_unavailable')
    else:
        error = None
        try:
            items = _sample(repo)
        except Blocked as exc:
            error = str(exc)
        except (OSError, ValueError, RecursionError, UnicodeError):
            error = 'invalid_public_repository_sample'
        observed = int(time.time())
        try:
            db.execute('BEGIN IMMEDIATE')
            if not eligible():
                return policy.blocked('repository_lookup_revoked')
            updated = db.execute('UPDATE scout_repo_samples SET items=?,error=?,started=?,expires=? WHERE repo=? AND started=?',
                       (None if error else json.dumps(items), error, observed,
                        observed + (3600 if error in {'repo_overlap_access_denied', 'repo_overlap_rate_limited'} else TTL),
                        repo, now)).rowcount
            if updated != 1:
                return policy.blocked('repository_lookup_reservation_changed')
            db.commit()
        except sqlite3.Error:
            return policy.blocked('repository_lookup_storage_unavailable')
        finally:
            if db.in_transaction:
                db.rollback()
        if error:
            return policy.blocked(error)
    if not eligible():
        return policy.blocked('repository_lookup_revoked')
    return {**_project(repo, title_hash(title), items, observed), 'cached': cached}
