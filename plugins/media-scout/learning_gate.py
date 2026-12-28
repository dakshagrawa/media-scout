"""Native owner authorization and source/evidence fencing for private references."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3

from . import policy
from .retention import fingerprint, safe_file

HEX = re.compile(r'[0-9a-f]{64}')


def command(db, root, owner, origin, raw, current_policy, current_origin):
    """Apply one native owner command. No tool or model may call this write path."""
    from . import learning

    verb, _, tail = raw.partition(' ')
    handle, _, statement = tail.partition(' ')
    if not HEX.fullmatch(handle) or (verb == 'retain-learning' and not 0 < len(statement) <= 1000):
        return policy.blocked('exact_reference_or_decision_and_owner_statement_required')
    if verb not in {'retain-learning', 'forget-learning', 'correct-learning'} or (verb == 'forget-learning' and statement):
        return policy.blocked('invalid_learning_command')
    revision = None
    if verb == 'correct-learning':
        expected, _, statement = statement.partition(' ')
        if not re.fullmatch(r'[1-9][0-9]{0,8}', expected) or not policy._text(statement, 1000):
            return policy.blocked('exact_reference_revision_and_statement_required')
        revision = int(expected)
    try:
        db.execute('BEGIN IMMEDIATE')
        bound = db.execute("SELECT value FROM catalog_meta WHERE key='owner_id'").fetchone()
        if bound != (owner,) or current_origin() != origin:
            return policy.blocked('learning_owner_or_origin_not_authorized')
        if verb == 'forget-learning':
            result = learning.forget(db, owner=owner, reference_id=handle)
        elif revision is not None:
            active = current_policy()
            if not active or 'learning' not in active['context_scopes']:
                return policy.blocked('private_learning_disabled')
            result = learning.correct(db, owner=owner, reference_id=handle, revision=revision, statement=statement)
            if current_policy() != active:
                return policy.blocked('learning_policy_revoked_before_save')
        else:
            active = current_policy()
            if not active or 'learning' not in active['context_scopes']:
                return policy.blocked('private_learning_disabled')
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='scout_decisions'").fetchone()
            if not exists:
                return policy.blocked('eligible_learning_decision_required')
            entry = db.execute('''SELECT d.receipt_id,d.result,r.source_url,r.platform,r.guild_id,r.parent_channel_id,
                                  r.chat_id,r.thread_id,r.session_key,m.evidence_hash,m.evidence_path,
                                  m.packet_version,m.coverage,m.claim_state,r.media_id
                                 FROM scout_decisions d JOIN receipts r ON r.receipt_id=d.receipt_id
                                 JOIN media m ON m.media_id=r.media_id WHERE d.id=? AND r.owner_id=?''',
                               (handle, owner)).fetchone()
            if not entry or entry[3:9] != origin:
                return policy.blocked('eligible_learning_decision_required')
            receipt, raw_decision, url = entry[:3]
            digest, path, packet, coverage, state, media = entry[9:]
            decision = json.loads(raw_decision)
            if (not HEX.fullmatch(digest or '') or state == 'running' or coverage != 'complete'
                    or decision.get('evidence_sha256') != digest or decision.get('packet_version') != packet
                    or decision.get('policy_revision') != active['revision'] or not any(
                        item.get('kind') == 'learning' and item.get('state') == 'candidate'
                        for item in decision.get('outcomes', []))):
                return policy.blocked('learning_decision_or_evidence_not_current')
            relative = Path(path).relative_to(root).as_posix()
            if relative != f'evidence/{media}-{digest[:16]}.md' or fingerprint(safe_file(root, relative))[1] != digest:
                return policy.blocked('saved_evidence_unavailable')
            learning.init(db)
            result = learning.retain(db, owner=owner, receipt_id=receipt, decision_id=handle,
                                     evidence_sha256=digest, source_url=url, statement=statement)
            if current_policy() != active:
                return policy.blocked('learning_policy_revoked_before_save')
        if current_origin() != origin:
            return policy.blocked('learning_origin_revoked_before_save')
        db.commit()
        # Do not echo private note text into the command's reply.
        return {name: result[name] for name in ('status', 'reason', 'reference_id', 'revision', 'reused') if name in result}
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        return policy.blocked('learning_storage_or_evidence_unavailable')
    finally:
        if db.in_transaction:
            db.rollback()
