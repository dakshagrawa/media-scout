"""Private, source-linked references; caller authenticates and owns transactions.

The caller must validate current decision/evidence authorization before retention.
No card is a verified fact or a personal memory. This module performs no commits,
rollbacks, connection management, logging, or access to application tables.
"""

import hashlib
import json
import re
import sqlite3
from urllib.parse import urlsplit

_HEX32 = re.compile(r'[0-9a-f]{32}\Z')
_HEX64 = re.compile(r'[0-9a-f]{64}\Z')
MAX_REVISION = 999_999_999
_PROVENANCE = ('reference_id', 'owner', 'receipt_id', 'decision_id', 'evidence_sha256', 'source_url', 'statement')


def _text(value, limit, name):
    if (not isinstance(value, str) or not value.strip() or len(value) > limit
            or not value.isprintable()):
        raise ValueError(f'invalid {name}')
    return value


def _hex(value, pattern, name):
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(f'invalid {name}')
    return value


def _url(value):
    _text(value, 2048, 'source_url')
    try:
        parts = urlsplit(value)
        if (parts.scheme != 'https' or not parts.netloc or not parts.hostname
                or parts.username is not None or parts.password is not None
                or any(c.isspace() for c in value) or '\\' in value):
            raise ValueError
        parts.port  # Reject malformed and out-of-range ports.
    except ValueError:
        raise ValueError('invalid source_url') from None
    return value


def init(db):
    """Create the catalog if absent, without committing the caller's transaction."""
    db.execute('''CREATE TABLE IF NOT EXISTS media_scout_references (
        reference_id TEXT PRIMARY KEY, owner TEXT NOT NULL,
        receipt_id TEXT NOT NULL, decision_id TEXT NOT NULL,
        evidence_sha256 TEXT NOT NULL, source_url TEXT NOT NULL,
        statement TEXT NOT NULL
    )''')


def retain(db, *, owner, receipt_id, decision_id, evidence_sha256, source_url, statement):
    """Retain exact provenance; return {'reference_id': str, 'reused': bool}.

    Raises ValueError for invalid fields or when the owner's 256-card cap is hit.
    Requires init(db); the caller owns and commits or rolls back the transaction.
    """
    fields = dict(owner=_text(owner, 128, 'owner'),
                  receipt_id=_hex(receipt_id, _HEX32, 'receipt_id'),
                  decision_id=_hex(decision_id, _HEX64, 'decision_id'),
                  evidence_sha256=_hex(evidence_sha256, _HEX64, 'evidence_sha256'),
                  source_url=_url(source_url),
                  statement=_text(statement, 1000, 'statement'))
    encoded = json.dumps(fields, sort_keys=True, ensure_ascii=True,
                         separators=(',', ':')).encode('utf-8')
    reference_id = hashlib.sha256(encoded).hexdigest()
    existing = db.execute('SELECT reference_id FROM media_scout_references WHERE reference_id = ? AND owner = ?',
                          (reference_id, owner)).fetchone()
    if not existing:
        existing = _same_statement(db, fields)
    if existing:
        return {'reference_id': existing[0], 'reused': True}
    cursor = db.execute('''INSERT INTO media_scout_references
        (reference_id, owner, receipt_id, decision_id, evidence_sha256, source_url, statement)
        SELECT ?, ?, ?, ?, ?, ?, ? WHERE
        (SELECT COUNT(*) FROM media_scout_references WHERE owner = ?) < 256''',
        (reference_id, owner, receipt_id, decision_id, evidence_sha256, source_url, statement, owner))
    if cursor.rowcount != 1:
        raise ValueError('owner reference limit reached')
    return {'reference_id': reference_id, 'reused': False}


def _same_statement(db, fields, exclude=''):
    return db.execute('''SELECT reference_id FROM media_scout_references WHERE owner=:owner
        AND receipt_id=:receipt_id AND decision_id=:decision_id AND evidence_sha256=:evidence_sha256
        AND source_url=:source_url AND statement=:statement AND reference_id<>:exclude
        ORDER BY reference_id LIMIT 1''', {**fields, 'exclude': exclude}).fetchone()


def _cards(cursor):
    keys = [column[0] for column in cursor.description]
    cards = []
    for row in cursor:
        value = dict(zip(keys, row))
        cards.append({**{key: value[key] for key in _PROVENANCE}, 'revision': value.get('revision', 1),
                      'classification': 'attributed_unverified'})
    return cards


def correct(db, *, owner, reference_id, revision, statement):
    """Replace the private claim while preserving its ID and evidence anchors."""
    _text(owner, 128, 'owner')
    _hex(reference_id, _HEX64, 'reference_id')
    _text(statement, 1000, 'statement')
    if type(revision) is not int or not 1 <= revision <= MAX_REVISION:
        raise ValueError('invalid reference revision')
    try:
        cursor = db.execute('SELECT * FROM media_scout_references WHERE owner = ? AND reference_id = ?',
                            (owner, reference_id))
    except sqlite3.OperationalError as exc:
        if str(exc) != 'no such table: media_scout_references':
            raise
        return {'status': 'not_found'}
    has_revision = any(column[0] == 'revision' for column in cursor.description)
    cards = _cards(cursor)
    if not cards:
        return {'status': 'not_found'}
    old = cards[0]
    current = old['revision']
    if statement == old['statement'] and current in {revision, revision + 1}:
        return dict(status='corrected', reference_id=reference_id, revision=current, reused=True)
    if current != revision:
        return dict(status='conflict', reason='reference_revision_changed')
    if current >= MAX_REVISION:
        return dict(status='conflict', reason='reference_revision_limit')
    if _same_statement(db, {**old, 'statement': statement}, exclude=reference_id):
        return dict(status='conflict', reason='reference_statement_exists')
    if not has_revision:
        # Caller holds the private writer transaction; stale/denied writes do not migrate.
        db.execute('ALTER TABLE media_scout_references ADD COLUMN revision INTEGER NOT NULL DEFAULT 1')
    updated = db.execute('''UPDATE media_scout_references SET statement=?, revision=revision+1
                            WHERE owner=? AND reference_id=? AND revision=?''',
                         (statement, owner, reference_id, revision))
    if updated.rowcount != 1:
        return dict(status='conflict', reason='reference_revision_changed')
    return dict(status='corrected', reference_id=reference_id, revision=revision + 1, reused=False)


def get(db, *, owner, reference_id):
    """Read one literal reference key without opening an unscoped search."""
    _text(owner, 128, 'owner')
    _hex(reference_id, _HEX64, 'reference_id')
    try:
        rows = _cards(db.execute('''SELECT * FROM media_scout_references
            WHERE owner=? AND reference_id=? LIMIT 1''', (owner, reference_id)))
    except sqlite3.OperationalError as exc:
        if str(exc) != 'no such table: media_scout_references':
            raise
        rows = []
    return {'status': 'found', 'reference': rows[0]} if rows else {'status': 'not_found'}


def search(db, *, owner, query):
    """Return {'results': [card, ...]}, at most 10 ordered by reference_id.

    Cards contain reference_id, revision, owner, receipt_id, decision_id, evidence_sha256,
    source_url, statement, and classification='attributed_unverified'. Query is
    a case-sensitive literal substring of statement. An absent catalog is empty.
    """
    _text(owner, 128, 'owner')
    _text(query, 128, 'query')
    try:
        rows = _cards(db.execute('''SELECT * FROM media_scout_references
            WHERE owner = ? AND instr(statement, ?) > 0 ORDER BY reference_id LIMIT 10''', (owner, query)))
    except sqlite3.OperationalError as exc:
        if str(exc) != 'no such table: media_scout_references':
            raise
        rows = []
    return {'results': rows}


def forget(db, *, owner, reference_id):
    """Return {'status': 'forgotten' | 'not_found'}; deletion is owner-scoped.

    With no catalog returns not_found without creating it. The caller owns the transaction.
    """
    _text(owner, 128, 'owner')
    _hex(reference_id, _HEX64, 'reference_id')
    try:
        cursor = db.execute('DELETE FROM media_scout_references WHERE owner = ? AND reference_id = ?',
                            (owner, reference_id))
    except sqlite3.OperationalError as exc:
        if str(exc) != 'no such table: media_scout_references':
            raise
        return {'status': 'not_found'}
    return {'status': 'forgotten' if cursor.rowcount else 'not_found'}
