"""Owner-authorized, metadata-only native review hold. No release or delivery path."""
import json
from pathlib import Path
import re
import sqlite3

from . import policy
from .bridge import BridgeError, NativeBridge
from .retention import fingerprint, safe_file

SLUG = re.compile(r'[a-z][a-z0-9-]{0,62}')
TITLE = 'Media Scout review request (not authorized to run)'


def _body(decision_id):
    return ('Owner requested review intake only. No execution, spend, or delivery is authorized. '
            'The source and evidence are retained in the owner-bound Scout catalog.\n\n'
            f'Review request: {decision_id}')


def verify_recorded(root, board, task_id, decision_id, dispatch):
    """Read back an existing hold, without reconciliation, creation or release."""
    NativeBridge(dispatch, root.parent.parent, board, None).verify_hold(
        f'scout-hold:{decision_id}', TITLE, _body(decision_id), task_id)


def _eligible(db, root, owner, origin, decision_id, active, owner_opt_out):
    row = db.execute('''SELECT d.result,r.receipt_id,r.source_text,r.platform,r.guild_id,
                        r.parent_channel_id,r.chat_id,r.thread_id,r.session_key,m.media_id,
                        m.evidence_path,m.evidence_hash,m.packet_version,m.coverage,m.claim_state
                        FROM scout_decisions d JOIN receipts r ON d.receipt_id=r.receipt_id
                        JOIN media m ON r.media_id=m.media_id WHERE d.id=? AND r.owner_id=?''',
                     (decision_id, owner)).fetchone()
    if not row or row[3:9] != origin or owner_opt_out(row[2]):
        return False
    decision = json.loads(row[0])
    media, path, digest, version, coverage, claim = row[9:]
    if (not policy.HEX.fullmatch(digest) or claim != 'saved' or coverage not in {'partial', 'complete'}
            or not re.fullmatch(r'[a-f0-9]{24}', media)
            or decision.get('decision_id') != decision_id or decision.get('receipt_id') != row[1]
            or decision.get('policy_revision') != active['revision'] or decision.get('executed') is not False
            or decision.get('coverage') != coverage or decision.get('packet_version') != version
            or decision.get('evidence_sha256') != digest or not any(
                x.get('kind') == 'review_candidate' and x.get('state') == 'candidate'
                and policy._text(x.get('question'), 240) for x in decision.get('outcomes', []))):
        return False
    relative = Path(path).relative_to(root).as_posix()
    return relative == f'evidence/{media}-{digest[:16]}.md' and fingerprint(safe_file(root, relative))[1] == digest


def hold(db, root, owner, origin, decision_id, current_origin, current_policy, current_board, owner_opt_out, dispatch):
    if not policy.HEX.fullmatch(decision_id):
        return policy.blocked('exact_review_decision_required')
    board, active = current_board(), current_policy()
    if not isinstance(board, str) or not SLUG.fullmatch(board) or not active or active['review_mode'] != 'candidate':
        return policy.blocked('review_hold_not_configured')
    key = f'scout-hold:{decision_id}'
    body = _body(decision_id)

    def authorized():
        return (current_origin() == origin and current_policy() == active and current_board() == board
                and db.execute("SELECT value FROM catalog_meta WHERE key='owner_id'").fetchone() == (owner,)
                and _eligible(db, root, owner, origin, decision_id, active, owner_opt_out))

    try:
        bridge = NativeBridge(dispatch, root.parent.parent, board, None)
        db.execute('BEGIN IMMEDIATE')
        if not authorized():
            return policy.blocked('review_decision_or_evidence_not_current')
        db.execute('''CREATE TABLE IF NOT EXISTS scout_review_holds (
            decision_id TEXT PRIMARY KEY, board TEXT NOT NULL, task_id TEXT NOT NULL DEFAULT '')''')
        previous = db.execute('SELECT board,task_id FROM scout_review_holds WHERE decision_id=?', (decision_id,)).fetchone()
        if previous and previous[0] != board:
            return policy.blocked('review_hold_board_changed')
        if not previous:
            db.execute('INSERT INTO scout_review_holds(decision_id,board) VALUES(?,?)', (decision_id, board))
        db.commit()
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, sqlite3.Error):
        return policy.blocked('review_storage_or_evidence_unavailable')
    finally:
        if db.in_transaction:
            db.rollback()

    try:
        if not authorized():
            return policy.blocked('review_decision_or_evidence_not_current')
        if not previous:
            task_id = bridge.create_hold(key, TITLE, body)
        elif previous[1]:
            task_id = previous[1]
        else:
            task_id = bridge.find_hold(key, TITLE, body)
        bridge.verify_hold(key, TITLE, body, task_id)
        db.execute('BEGIN IMMEDIATE')
        if not authorized():
            return {'status': 'unconfirmed', 'reason': 'authorization_changed_after_queue_write', 'dispatched_by_scout': False}
        stored = db.execute('UPDATE scout_review_holds SET task_id=? WHERE decision_id=? AND board=? AND task_id IN (?,?)',
                            (task_id, decision_id, board, '', task_id)).rowcount
        if stored != 1:
            raise ValueError('native hold binding changed')
        db.commit()
        return dict(status='held', task_id=task_id, board=board, executed=False, delivered=False,
                    reused=bool(previous), reason='reviewer_execution_not_authorized')
    except (BridgeError, OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        return dict(status='unconfirmed', reason='native_hold_not_verified_no_new_create_on_replay', dispatched_by_scout=False)
    finally:
        if db.in_transaction:
            db.rollback()
