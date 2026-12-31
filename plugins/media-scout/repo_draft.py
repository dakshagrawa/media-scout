"""Local working text, distinct from GitHub publication and owner approval."""
import json
import sqlite3

from . import policy, repo_choice, repo_overlap

FIELDS = {'title': 160, 'problem': 800, 'change': 800, 'acceptance': 600}
MAX_PER_RECEIPT = 8


def _valid(value):
    return (isinstance(value, dict) and value.keys() == FIELDS.keys()
            and all(policy._text(value[k], limit) for k, limit in FIELDS.items()))


def _read_row(db, key, scope):
    row = db.execute('SELECT CASE WHEN length(content)<=32768 THEN content END,digest '
                     'FROM scout_repo_drafts WHERE id=? AND receipt_id=?', (key, scope['receipt_id'])).fetchone()
    if row is None:
        return None
    saved = json.loads(row[0])
    if (not _valid(saved) or policy._hash(saved) != row[1]
            or repo_overlap.title_hash(saved['title']) != scope['title_sha256']):
        raise ValueError('stored draft does not match its bound scope')
    return saved


def outcome_metadata(db, decision, active, trusted, read_allowlist):
    """Project a verified local disposition from an already admitted decision."""
    def result(status, **fields):
        return dict(status=status, publication_authorized=False, duplicate_clearance=False, **fields)

    mode = active.get('repo_issue_mode', 'draft')
    kind, reason = ('repo_improvement', policy.REPOSITORY_DRAFT_REASON) if mode == 'draft' else (
        'ask_owner', policy.REPOSITORY_QUESTION_REASON)
    if ('repositories' not in active['context_scopes'] or mode not in ('ask', 'draft')
            or not any(e['kind'] == kind and e.get('reason') == reason for e in decision['outcomes'])):
        return None
    try:
        scope = repo_choice._scope(decision)
        repo, digest = scope['repository'], scope['title_sha256']

        def current():
            return (trusted() and repo_overlap.allowed_repository(repo, read_allowlist())
                    and repo_overlap.cached_context(db, repo, digest, trusted=trusted,
                                                   read_allowlist=read_allowlist) == decision['context'])

        if (not isinstance(digest, str) or not policy.HEX.fullmatch(digest)
                or decision['context'].get('status') != 'no_exact_match_in_sample' or not current()):
            return result('unconfirmed')
        status = 'draft_not_saved'
        fields = {}
        if mode == 'ask':
            _, choice = repo_choice._record(db, decision)
            if not choice:
                return result('awaiting_owner') if current() else result('unconfirmed')
            if choice['choice'] == 'dismiss':
                return result('dismissed') if current() else result('unconfirmed')
            status = 'kept_private'
        key = policy._hash(['private_issue_draft_v1', scope])
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scout_repo_drafts'").fetchone()
        if exists and _read_row(db, key, scope) is not None:
            status, fields = 'private_draft_saved', {'draft_id': key}
        return result(status, **fields) if current() else result('unconfirmed')
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, sqlite3.Error):
        return result('unconfirmed')


def access(db, root, owner, origin, args, active, trusted, read_allowlist, owner_opt_out, *, writing):
    decision_id = args.get('decision_id')
    if not isinstance(decision_id, str) or not policy.HEX.fullmatch(decision_id):
        return policy.blocked('exact_repository_decision_required')
    content = args.get('issue_draft')
    if (writing and not _valid(content)) or (not writing and 'issue_draft' in args):
        return policy.blocked('invalid_private_repository_draft')
    mode = active.get('repo_issue_mode', 'draft')
    if 'repositories' not in active['context_scopes'] or mode not in ('draft', 'ask') or not trusted():
        return policy.blocked('repository_draft_not_authorized')

    def eligible():
        kind, reason = ('repo_improvement', policy.REPOSITORY_DRAFT_REASON) if mode == 'draft' else (
            'ask_owner', policy.REPOSITORY_QUESTION_REASON)
        candidate = repo_choice.load_candidate(db, root, owner, origin, decision_id, active, owner_opt_out,
                                              read_allowlist, kind=kind, reason=reason)
        if candidate and mode == 'ask':
            _, selection = repo_choice._record(db, candidate)
            if not selection or selection['choice'] != 'keep-private':
                return None
        return candidate

    def current(candidate):
        return (eligible() == candidate and repo_overlap.cached_context(db, candidate['context']['repository'],
                candidate['repository_title_sha256'], trusted=trusted, read_allowlist=read_allowlist) == candidate['context'])

    try:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scout_decisions'").fetchone():
            return policy.blocked('repository_draft_candidate_not_current')
        if writing:
            db.execute('BEGIN IMMEDIATE')
        candidate = eligible()
        if not candidate:
            return policy.blocked('repository_draft_candidate_not_current')
        scope = repo_choice._scope(candidate)
        key = policy._hash(['private_issue_draft_v1', scope])
        if writing and repo_overlap.title_hash(content['title']) != scope['title_sha256']:
            return policy.blocked('repository_draft_title_mismatch')
        if writing:
            db.execute('''CREATE TABLE IF NOT EXISTS scout_repo_drafts (
                id TEXT PRIMARY KEY, receipt_id TEXT NOT NULL, content TEXT NOT NULL, digest TEXT NOT NULL)''')
        elif not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scout_repo_drafts'").fetchone():
            return policy.blocked('private_repository_draft_not_found')
        receipt = scope['receipt_id']
        saved = _read_row(db, key, scope)
        if saved is not None:
            if writing and saved != content:
                return policy.blocked('different_repository_draft_already_saved')
            content = saved
        elif not writing:
            return policy.blocked('private_repository_draft_not_found')
        elif db.execute('SELECT COUNT(*) FROM scout_repo_drafts WHERE receipt_id=?', (receipt,)).fetchone()[0] >= MAX_PER_RECEIPT:
            return policy.blocked('repository_draft_limit')
        digest = policy._hash(content)
        if not current(candidate):
            return policy.blocked('repository_draft_sample_or_authority_changed')
        if writing and saved is None:
            cursor = db.execute('INSERT INTO scout_repo_drafts VALUES(?,?,?,?)', (key, receipt, policy._json(content), digest))
            if cursor.rowcount != 1:
                return policy.blocked('repository_draft_storage_unavailable')
            if not trusted() or not repo_overlap.allowed_repository(scope['repository'], read_allowlist()):
                return policy.blocked('repository_draft_sample_or_authority_changed')
            db.commit()
        result = dict(status='private_draft_saved' if writing else 'private_draft_found', draft_id=key,
                      draft_sha256=digest, repository=scope['repository'], publication_authorized=False,
                      duplicate_clearance=False, trust='scout_draft_unverified')
        return {**result, 'reused': saved is not None} if writing else {**result, 'issue_draft': content}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        return policy.blocked('repository_draft_storage_unavailable')
    finally:
        if db.in_transaction:
            db.rollback()
