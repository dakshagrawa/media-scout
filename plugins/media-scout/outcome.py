"""Read a scoped saved proposal, without rerunning triage or verifying delivery."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import unicodedata

from . import policy
from .retention import fingerprint, safe_file

KINDS = policy.OUTCOMES | {'local_only', 'no_action', 'check_existing_item', 'check_context',
                         'repository_review_candidate', 'review_candidate'}
NON_ACTIONS = {'local_only', 'no_action'}
REASONS = {
    'no_action': frozenset(('reported_duplicate', 'reported_out_of_scope', 'repository_issue_mode_off',
                            'no_supported_outcome_requested')),
    'reference': frozenset(('scout_reported_relevant_reference',)),
    'learning': frozenset(('learning_requires_verified_claims',)),
    'improve_skill': frozenset(('current_profile_registration_check_fit', 'existing_skill_in_operator_snapshot')),
    'check_context': frozenset(('no_trusted_current_overlap_proof',)),
    'check_existing_item': frozenset(('exact_title_match_verify_substantive_overlap',)),
    'repo_improvement': frozenset((policy.REPOSITORY_DRAFT_REASON,)),
    'repository_review_candidate': frozenset(('repository_issue_review_no_dispatch',)),
    'review_candidate': frozenset(('reported_material_uncertainty_no_dispatch',)),
    'ask_owner': frozenset(('scout_suggestion_requires_separate_review', policy.REPOSITORY_QUESTION_REASON)),
    'research': frozenset(('scout_suggestion_requires_separate_review', 'learning_requires_verified_claims')),
    'defer': frozenset(('missing_usable_evidence_or_relevance', 'repository_issue_review_disabled',
                        'scout_suggestion_requires_separate_review', policy.UNQUALIFIED_CLASSIFIER)),
}


UNAVAILABLE = 'receipt_not_available_in_this_thread'
STALE = 'decision_or_evidence_not_current'
RATINGS = {'useful', 'not-useful', 'reset'}
MAX_REVISION = 2_147_483_647
REFERENCE_LIMIT = 5


def _existing_catalog():
    from hermes_constants import get_hermes_home

    root = get_hermes_home() / 'plugin-data/media-scout'
    catalog = root / 'data.db'
    if root.parent.is_symlink() or root.is_symlink() or catalog.is_symlink() or not catalog.is_file():
        return None
    return catalog


def _connect(catalog, mode):
    return closing(sqlite3.connect(catalog.absolute().as_uri() + f'?mode={mode}', uri=True, timeout=1))


def read(receipt_id, decision_id, owner, origin, config, read_policy, authorized, *, explain=False):
    catalog = _existing_catalog()
    if catalog is None:
        return policy.blocked(UNAVAILABLE)
    with _connect(catalog, 'ro') as db:
        db.execute('BEGIN')
        return _projection(db, catalog.parent, receipt_id, decision_id, owner, origin, config, read_policy, authorized,
                           explain=explain)


def _has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def _packet_text(text, limit):
    # Match the excerpt's display-only projection, not a general sanitizer.
    text = re.sub(r'(?i)(?:https?://|www\.)\S+', ' ', unicodedata.normalize('NFKC', text))
    return ' '.join(''.join(c if c in ',!?;' or unicodedata.category(c)[0] in 'LMN' else ' '
                            for c in text).split())[:limit].rstrip()


def _summary_matches_evidence(root, media, digest, summary):
    relative = f'evidence/{media}-{digest[:16]}.md'
    path = safe_file(root, relative)
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return False
        data = stream.read(40_001)
    delimiter = b'\n\n## Self-reported coverage and observations\n\n'
    prefix = b'# Media evidence\n\n' + summary.encode('utf-8') + delimiter
    return (len(data) <= 40_000 and hashlib.sha256(data).hexdigest() == digest
            and data.startswith(prefix) and data.count(delimiter) == 1)


def review_packet(receipt_id, decision_id, owner, origin, config, read_policy, authorized, owner_opt_out):
    catalog = _existing_catalog()
    if catalog is None:
        return policy.blocked(UNAVAILABLE)

    def project():
        if _existing_catalog() != catalog:
            return policy.blocked(UNAVAILABLE)
        with _connect(catalog, 'ro') as db:
            db.execute('BEGIN')
            view = _projection(db, catalog.parent, receipt_id, decision_id, owner, origin,
                               config, read_policy, authorized)
            if 'outcomes' not in view:
                return view
            active = policy.snapshot(read_policy())
            row = db.execute('''SELECT r.source_text,m.summary,d.result FROM receipts r
                JOIN media m ON m.media_id=r.media_id JOIN scout_decisions d ON d.receipt_id=r.receipt_id
                WHERE r.receipt_id=? AND d.id=? AND r.owner_id=?
                AND typeof(r.source_text)='text' AND length(r.source_text)<=16000
                AND length(CAST(r.source_text AS BLOB))<=64000 AND instr(r.source_text,char(0))=0
                AND typeof(m.summary)='text' AND length(m.summary) BETWEEN 1 AND 4000
                AND length(CAST(m.summary AS BLOB))<=16000 AND instr(m.summary,char(0))=0
                AND typeof(d.result)='text' AND length(d.result)<=32768
                AND length(CAST(d.result AS BLOB))<=131072 AND instr(d.result,char(0))=0''',
                             (receipt_id, decision_id, owner)).fetchone()
            if not row or active['review_mode'] != 'candidate' or owner_opt_out(row[0]):
                return policy.blocked(STALE)
            decision = json.loads(row[2])
            candidates = [e for e in decision['outcomes'] if e['kind'] == 'review_candidate']
            if (decision['assessment_origin'] != policy.SUGGESTION or decision['policy_revision'] != active['revision']
                    or len(candidates) != 1
                    or 'repository_review_candidate' in view['outcomes'] or view['coverage'] not in ('partial', 'complete')
                    or candidates[0].get('reason') != 'reported_material_uncertainty_no_dispatch'
                    or not policy._text(candidates[0].get('question'), 240)
                    or not isinstance(row[1], str) or not 0 < len(row[1]) <= 4000):
                return policy.blocked(STALE)
            media = db.execute('SELECT media_id FROM receipts WHERE receipt_id=? AND owner_id=?',
                               (receipt_id, owner)).fetchone()[0]
            if not _summary_matches_evidence(catalog.parent, media, view['evidence_sha256'], row[1]):
                return policy.blocked(STALE)
            summary, question = _packet_text(row[1], 480), _packet_text(candidates[0]['question'], 240)
            if not summary or not question or not authorized() or policy.snapshot(read_policy()) != active:
                return policy.blocked(STALE)
            return dict(status='preview', receipt_id=receipt_id, decision_id=decision_id,
                        evidence_sha256=view['evidence_sha256'], packet_version=view['packet_version'],
                        coverage=view['coverage'], summary={'text': summary, 'attribution': 'scout_saved_summary',
                        'trust': 'unverified'}, question={'text': question, 'attribution': 'scout_reported',
                        'trust': 'untrusted'}, reason='reported_material_uncertainty_no_dispatch',
                        permitted_effects=[], preview_only=True, delivery='native_command_reply_unverified')
    try:
        first = project()
        if first.get('status') != 'preview':
            return first
        return first if project() == first else policy.blocked(STALE)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError, sqlite3.Error):
        return policy.blocked(STALE)


def _learning_projection(db, owner, receipt_id, decision_id, digest):
    rows = db.execute('''SELECT reference_id FROM media_scout_references
        WHERE owner=? AND receipt_id=? AND decision_id=? AND evidence_sha256=?
        ORDER BY reference_id LIMIT ?''', (owner, receipt_id, decision_id, digest, REFERENCE_LIMIT + 1)).fetchall() if (
        _has_table(db, 'media_scout_references')) else []
    if any(not isinstance(ref, str) or not policy.HEX.fullmatch(ref) for ref, in rows):
        return {'status': 'unconfirmed', 'reference_ids': [], 'more': False}
    return {'status': 'retained' if rows else 'not_retained',
            'reference_ids': [ref for ref, in rows[:REFERENCE_LIMIT]], 'more': len(rows) > REFERENCE_LIMIT}


def _rationale(entries, diagnostic):
    rows = []
    for entry in entries:
        kind, reason = entry['kind'], entry.get('reason')
        if kind == 'local_only':
            reason = 'owner_local_only'
        elif (not isinstance(reason, str) or reason not in REASONS.get(kind, ())
              or (reason == policy.UNQUALIFIED_CLASSIFIER and not diagnostic)):
            reason = 'rationale_unavailable'
        rows.append(dict(kind=kind, reason=reason,
                         suggests_owner_input=kind == 'ask_owner' and reason != 'rationale_unavailable'))
    return rows


def _projection(db, root, receipt_id, decision_id, owner, origin, config, read_policy, authorized, *, explain=False):
    item = db.execute('''SELECT m.media_id,m.evidence_path,m.evidence_hash,m.packet_version,m.coverage,m.claim_state
        FROM receipts r JOIN media m ON m.media_id=r.media_id
        JOIN catalog_meta b ON b.key='owner_id' AND b.value=r.owner_id
        WHERE r.receipt_id=? AND r.owner_id=? AND r.platform=? AND r.guild_id=? AND r.parent_channel_id=?
        AND r.chat_id=? AND r.thread_id=? AND r.session_key=? AND r.chat_type='thread' ''',
                      (receipt_id, owner, *origin)).fetchone()
    if not item or not authorized():
        return policy.blocked(UNAVAILABLE)

    row = db.execute('SELECT CASE WHEN length(result)<=32768 THEN result END FROM scout_decisions '
                     'WHERE id=? AND receipt_id=?', (decision_id, receipt_id)).fetchone() if _has_table(db, 'scout_decisions') else None
    if not row:
        return policy.blocked('decision_not_available_for_receipt')
    try:
        decision = json.loads(row[0])
        active = policy.snapshot(read_policy())
        media, path, digest, version, coverage, state = item
        if (active is None or not re.fullmatch(r'[a-f0-9]{24}', media) or not policy.HEX.fullmatch(digest)
                or type(version) is not int or version <= 0 or state != 'saved'
                or coverage not in {'partial', 'complete', 'blocked'} or not isinstance(decision, dict)
                or decision.get('status') != 'recorded' or decision.get('route') != 'local'
                or decision.get('executed') is not False
                or decision.get('assessment_origin') not in (policy.SUGGESTION, policy.UNQUALIFIED_CLASSIFIER)
                or decision.get('decision_id') != decision_id or decision.get('receipt_id') != receipt_id
                or decision.get('packet_version') != version or decision.get('coverage') != coverage
                or decision.get('evidence_sha256') != digest or decision.get('policy_revision') != active['revision']):
            return policy.blocked(STALE)
        relative = f'evidence/{media}-{digest[:16]}.md'
        if Path(path) != root / relative:
            return policy.blocked(STALE)
        file = safe_file(root, relative)
        if file.stat().st_size > 40_000 or fingerprint(file)[1] != digest:
            return policy.blocked(STALE)
        entries = decision.get('outcomes')
        if not isinstance(entries, list) or not 1 <= len(entries) <= 12:
            return policy.blocked(STALE)
        kinds = []
        for entry in entries:
            kind = entry.get('kind') if isinstance(entry, dict) else None
            if (not isinstance(kind, str) or kind not in KINDS or kind in kinds
                    or entry.get('state') != ('not_executed' if kind in NON_ACTIONS else 'candidate')):
                return policy.blocked(STALE)
            kinds.append(kind)
        diagnostic = decision['assessment_origin'] == policy.UNQUALIFIED_CLASSIFIER
        if diagnostic and entries != [dict(kind='defer', state='candidate', reason=policy.UNQUALIFIED_CLASSIFIER)]:
            return policy.blocked(STALE)
        hold = None
        if 'review_candidate' in kinds and _has_table(db, 'scout_review_holds'):
            binding = db.execute('SELECT board,task_id FROM scout_review_holds WHERE decision_id=?',
                                 (decision_id,)).fetchone()
            if binding:
                board, task_id = binding
                if (board == config('held_handoff_board', '') and re.fullmatch(r'[a-z][a-z0-9-]{0,62}', board)
                        and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}', task_id)):
                    hold = dict(status='recorded_not_rechecked', task_id=task_id, board=board)
                else:
                    hold = dict(status='unconfirmed')
        details = {}
        if explain:
            details['rationale'] = _rationale(entries, diagnostic)
        if 'learning' in kinds and 'learning' in active['context_scopes']:
            details['learning'] = _learning_projection(db, owner, receipt_id, decision_id, digest)
        if 'repository_title_sha256' in decision:
            from .repo_draft import outcome_metadata

            repository = outcome_metadata(db, decision, active, authorized,
                                          lambda: config('public_overlap_repositories', []))
            if repository is not None:
                details['repository'] = repository
        if not authorized() or policy.snapshot(read_policy()) != active:
            return policy.blocked(STALE)
    except (OSError, ValueError, TypeError, RecursionError):
        return policy.blocked(STALE)
    if all(kind in NON_ACTIONS for kind in kinds):
        status = 'no_action'
    elif kinds == ['defer']:
        status = 'blocked'
    else:
        status = 'proposed'
    return dict(status=status, receipt_id=receipt_id, decision_id=decision_id, packet_version=version,
                evidence_sha256=digest, coverage=coverage, outcomes=kinds,
                basis=policy.UNQUALIFIED_CLASSIFIER if diagnostic else 'saved_unverified_proposal',
                executed=False, hold=hold, delivery='native_command_reply_unverified', **details)


def hold_status(receipt_id, decision_id, owner, origin, config, read_policy, authorized, dispatch):
    from . import review_hold

    catalog = _existing_catalog()
    if catalog is None:
        return policy.blocked(UNAVAILABLE)

    def project():
        if _existing_catalog() != catalog:
            return policy.blocked(UNAVAILABLE)
        with _connect(catalog, 'ro') as db:
            db.execute('BEGIN')
            return _projection(db, catalog.parent, receipt_id, decision_id, owner, origin,
                               config, read_policy, authorized)

    initial = project()
    if 'outcomes' not in initial:
        return initial
    hold = initial['hold']
    delivery = 'native_command_reply_unverified'
    unconfirmed = dict(status='unconfirmed', delivery=delivery)
    if hold is None:
        return dict(status='not_recorded', delivery=delivery)
    if hold['status'] != 'recorded_not_rechecked' or not authorized():
        return unconfirmed
    try:
        review_hold.verify_recorded(catalog.parent, hold['board'], hold['task_id'], decision_id, dispatch)
        # Do not hold a SQLite transaction across the native read. Re-admit the
        # decision and the exact binding against a fresh local snapshot instead.
        if project() != initial:
            return unconfirmed
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, sqlite3.Error):
        return unconfirmed
    return dict(status='verified_unassigned_hold', task_id=hold['task_id'], executed=False,
                delivered=False, delivery=delivery)


def feedback(receipt_id, decision_id, owner, origin, config, read_policy, authorized, *, edit=None):
    """Store only an owner's rating, not a permission, fact, or routing rule."""
    catalog = _existing_catalog()
    if catalog is None:
        return policy.blocked(UNAVAILABLE)
    with _connect(catalog, 'rw' if edit is not None else 'ro') as db:
        db.execute('BEGIN IMMEDIATE' if edit is not None else 'BEGIN')
        args = (db, catalog.parent, receipt_id, decision_id, owner, origin, config, read_policy, authorized)
        projected = _projection(*args)
        if 'outcomes' not in projected:
            return projected
        exists = _has_table(db, 'scout_proposal_feedback')
        row = db.execute('SELECT revision,rating FROM scout_proposal_feedback WHERE decision_id=? AND receipt_id=?',
                         (decision_id, receipt_id)).fetchone() if exists else None
        revision, rating = row or (0, None)
        if edit is not None:
            expected, value = edit
            if expected != revision or revision >= MAX_REVISION:
                return policy.blocked('feedback_revision_changed')
            if not exists:
                db.execute('''CREATE TABLE scout_proposal_feedback (
                    decision_id TEXT PRIMARY KEY, receipt_id TEXT NOT NULL,
                    revision INTEGER NOT NULL, rating TEXT CHECK (rating IN ('useful', 'not-useful')))''')
            revision, rating = revision + 1, None if value == 'reset' else value
            db.execute('''INSERT INTO scout_proposal_feedback VALUES (?,?,?,?)
                ON CONFLICT(decision_id) DO UPDATE SET revision=excluded.revision,rating=excluded.rating
                WHERE receipt_id=excluded.receipt_id''', (decision_id, receipt_id, revision, rating))
            if db.execute('SELECT revision,rating FROM scout_proposal_feedback WHERE decision_id=? AND receipt_id=?',
                          (decision_id, receipt_id)).fetchone() != (revision, rating):
                return policy.blocked('feedback_not_confirmed')
            if _projection(*args) != projected:
                return policy.blocked(STALE)
            db.commit()
    return dict(status='recorded' if edit is not None else 'found', receipt_id=receipt_id, decision_id=decision_id,
                feedback=dict(revision=revision, rating=rating), authorizes_actions=False)