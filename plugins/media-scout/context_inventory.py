"""Offline lookup over an explicitly supplied, owner-scoped inventory snapshot.

This module neither discovers installed resources nor persists learning. Invalid
snapshots fail closed; results contain only the schema's approved fields.
"""

import re

SCOPES = frozenset(('skills', 'tools', 'repositories', 'learning'))
MAX_AGE = 24 * 60 * 60
MAX_ENTRIES = 1000
MAX_ALIASES = 20
MAX_TEXT = 128

# Deliberately conservative: inventories are labels, not a secret/URL channel.
_SAFE = re.compile(r"^[\w .+@()-]+$", re.UNICODE)
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")
_PLUGIN_SKILL = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,63}:[A-Za-z][A-Za-z0-9_-]{0,63}')
_SENSITIVE = re.compile(
    r"(?i)(?:https?|ftp|file)\s*:|www\.|\b(?:password|passwd|secret|token|api[ _-]?key|credential|bearer)\b|(?:sk|ghp|github_pat|xox[baprs])[-_][a-z0-9_-]{8,}|[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}"
)


def _text(value):
    return (type(value) is str and 0 < len(value) <= MAX_TEXT
            and value == value.strip() and bool(_SAFE.fullmatch(value))
            and not _SENSITIVE.search(value))


def valid_query(scope, value):
    if _text(value):
        return True
    pattern = _REPO if scope == 'repositories' else _PLUGIN_SKILL if scope == 'skills' else None
    return (pattern is not None and type(value) is str and len(value) <= MAX_TEXT
            and bool(pattern.fullmatch(value)) and not _SENSITIVE.search(value))


def _entry(value):
    if (type(value) is not dict or type(value.get('scope')) is not str
            or value['scope'] not in SCOPES):
        return None
    scope = value['scope']
    if not valid_query(scope, value.get('id')) or not _text(value.get('label')):
        return None
    aliases = value.get('aliases')
    if type(aliases) is not list or len(aliases) > MAX_ALIASES or not all(valid_query(scope, a) for a in aliases):
        return None
    result = {'scope': value['scope'], 'id': value['id'],
              'label': value['label'], 'aliases': list(aliases)}
    if 'version' in value:
        if not _text(value['version']):
            return None
        result['version'] = value['version']
    return result


def lookup(snapshot, *, owner_id, enabled_scopes, scope, query, now):
    """Return a status and, for one unambiguous match, its safe projection.

    Authorization is checked first; malformed inputs/snapshots are unavailable.
    Future captures are unavailable rather than being treated as fresh.
    """
    if (type(scope) is not str or scope not in SCOPES
            or type(enabled_scopes) not in (list, tuple, set, frozenset)
            or scope not in enabled_scopes or not _text(owner_id)):
        return {'status': 'forbidden'}
    if type(snapshot) is not dict:
        return {'status': 'unavailable'}
    snapshot_owner = snapshot.get('owner_id')
    if not _text(snapshot_owner):
        return {'status': 'unavailable'}
    if snapshot_owner != owner_id:
        return {'status': 'forbidden'}
    captured = snapshot.get('captured_at')
    entries = snapshot.get('entries')
    if (type(snapshot.get('version')) is not int or snapshot['version'] != 1
            or type(captured) is not int or type(now) is not int
            or captured < 0 or now < 0 or captured > now
            or type(entries) is not list or len(entries) > MAX_ENTRIES
            or not valid_query(scope, query)):
        return {'status': 'unavailable'}
    projected = []
    for raw in entries:
        item = _entry(raw)
        if item is None:
            return {'status': 'unavailable'}
        projected.append(item)
    if now - captured > MAX_AGE:
        return {'status': 'stale'}
    needle = query.casefold()
    matches = []
    for item in projected:
        if item['scope'] == scope and any(needle == field.casefold() for field in
                                           (item['id'], item['label'], *item['aliases'])):
            if item not in matches:
                matches.append(item)
    if not matches:
        return {'status': 'not_found'}
    if len(matches) > 1:
        return {'status': 'ambiguous'}
    return {'status': 'found', 'entry': matches[0]}
