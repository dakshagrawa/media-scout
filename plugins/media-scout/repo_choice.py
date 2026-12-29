"""Native advisory picker and exact owner-only private repository decision."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3

from . import policy, repo_overlap
from .retention import fingerprint, safe_file

CHOICES = {'keep-private': 'Keep as a private candidate', 'dismiss': 'Dismiss this candidate'}


def _scope(decision):
    return dict(repository=decision['context']['repository'], receipt_id=decision['receipt_id'],
                evidence_sha256=decision['evidence_sha256'], packet_version=decision['packet_version'],
                policy_revision=decision['policy_revision'], title_sha256=decision['repository_title_sha256'])


def _record(db, decision):
    scope = _scope(decision)
    key = policy._hash(['repo_owner_choice_v1', scope])
    previous = db.execute('SELECT result FROM scout_decisions WHERE id=? AND receipt_id=?',
                          (key, scope['receipt_id'])).fetchone()
    if not previous:
        return key, None
    result = json.loads(previous[0])
    if (result.get('status') != 'owner_choice_recorded' or result.get('choice_id') != key
            or not isinstance(result.get('proposal_id'), str) or not policy.HEX.fullmatch(result['proposal_id'])
            or result.get('scope') != scope or result.get('choice') not in CHOICES):
        raise ValueError('repository choice record unavailable')
    return key, result


def _public(result):
    return {**{key: result[key] for key in ('status', 'proposal_id', 'choice_id', 'choice')},
            'executed': False, 'publication_authorized': False}


def apply_choice(db, decision):
    """Append the owner's current disposition to a fresh proposal without rewriting it."""
    if 'repository_title_sha256' not in decision:
        return decision
    _, result = _record(db, decision)
    if not result:
        return decision
    keep = result['choice'] == 'keep-private'
    outcome = dict(kind='repo_improvement' if keep else 'no_action', state='candidate' if keep else 'not_executed',
                   reason='owner_kept_private_candidate' if keep else 'owner_dismissed_repository_candidate')
    return {**decision, 'owner_choice': _public(result), 'outcomes': [
        outcome if entry['reason'] == policy.REPOSITORY_QUESTION_REASON else entry for entry in decision['outcomes']]}


def load_candidate(db, root, owner, origin, decision_id, active, owner_opt_out, read_allowlist, *, kind, reason):
    row = db.execute('''SELECT d.result,r.receipt_id,r.source_text,r.platform,r.guild_id,
                        r.parent_channel_id,r.chat_id,r.thread_id,r.session_key,m.media_id,
                        m.evidence_path,m.evidence_hash,m.packet_version,m.coverage,m.claim_state
                        FROM scout_decisions d JOIN receipts r ON d.receipt_id=r.receipt_id
                        JOIN media m ON r.media_id=m.media_id WHERE d.id=? AND r.owner_id=?''',
                     (decision_id, owner)).fetchone()
    if not row or row[3:9] != origin or owner_opt_out(row[2]):
        return None
    decision = json.loads(row[0])
    media, path, digest, version, coverage, state = row[9:]
    if (not isinstance(media, str) or not re.fullmatch(r'[a-f0-9]{24}', media)
            or not isinstance(digest, str) or not policy.HEX.fullmatch(digest)
            or state != 'saved' or coverage not in ('partial', 'complete')
            or decision.get('decision_id') != decision_id or decision.get('receipt_id') != row[1]
            or decision.get('policy_revision') != active['revision'] or decision.get('executed') is not False
            or decision.get('evidence_sha256') != digest or decision.get('packet_version') != version
            or decision.get('coverage') != coverage or not any(
                x.get('kind') == kind and x.get('state') == 'candidate' and x.get('reason') == reason
                for x in decision.get('outcomes', []))):
        return None
    context, title_digest = decision.get('context'), decision.get('repository_title_sha256')
    if (not isinstance(context, dict) or context.get('status') != 'no_exact_match_in_sample'
            or context.get('publication_authorized') is not False
            or not repo_overlap.allowed_repository(context.get('repository'), read_allowlist())
            or not isinstance(title_digest, str) or not policy.HEX.fullmatch(title_digest)):
        return None
    relative = Path(path).relative_to(root).as_posix()
    if relative != f'evidence/{media}-{digest[:16]}.md' or fingerprint(safe_file(root, relative))[1] != digest:
        return None
    return decision


def _eligible(db, root, owner, origin, decision_id, active, owner_opt_out, read_allowlist):
    return load_candidate(db, root, owner, origin, decision_id, active, owner_opt_out, read_allowlist,
                          kind='ask_owner', reason=policy.REPOSITORY_QUESTION_REASON)


def command(db, root, owner, origin, raw_args, *, current_origin, current_policy, owner_opt_out,
            read_allowlist, ask_choice):
    parts = raw_args.split()
    if (len(parts) not in (2, 3) or not policy.HEX.fullmatch(parts[1])
            or (len(parts) == 3 and parts[2] not in CHOICES)):
        return policy.blocked('usage_decide_repo_decision_id_optional_keep_private_or_dismiss')
    decision_id = parts[1]
    selected = parts[2] if len(parts) == 3 else None

    active = current_policy()

    def trusted():
        return (current_origin() == origin and current_policy() == active
                and db.execute("SELECT value FROM catalog_meta WHERE key='owner_id'").fetchone() == (owner,))

    def fresh(decision):
        context = decision['context']
        return repo_overlap.cached_context(db, context['repository'], decision['repository_title_sha256'],
                    trusted=trusted, read_allowlist=read_allowlist) == context

    try:
        if not active or active.get('repo_issue_mode') != 'ask' or 'repositories' not in active['context_scopes']:
            return policy.blocked('repository_ask_mode_not_current')
        if selected:
            db.execute('BEGIN IMMEDIATE')
        if not trusted():
            return policy.blocked('owner_or_origin_not_authorized')
        decision = _eligible(db, root, owner, origin, decision_id, active, owner_opt_out, read_allowlist)
        if decision is None:
            return policy.blocked('repository_question_not_current')
        key, result = _record(db, decision)
        if result:
            if not trusted() or not repo_overlap.allowed_repository(decision['context']['repository'], read_allowlist()):
                return policy.blocked('repository_question_not_current')
            if selected and result['choice'] != selected:
                return policy.blocked('different_repository_choice_already_recorded')
            return {**_public(result), 'reused': True}
        if not fresh(decision):
            return policy.blocked('repository_sample_changed_or_expired')
        if not selected:
            if not callable(ask_choice):
                return policy.blocked('native_repository_picker_unavailable')
            repo = decision['context']['repository']
            answer = ask_choice(f'What should Scout do with the proposed improvement for {repo}? Nothing will be published.',
                                [dict(value=value, label=label) for value, label in CHOICES.items()])
            if not isinstance(answer, str) or answer not in CHOICES:
                return policy.blocked('no_native_repository_choice')
            if not trusted() or _eligible(db, root, owner, origin, decision_id, active, owner_opt_out,
                                          read_allowlist) != decision or not fresh(decision):
                return policy.blocked('repository_question_changed_while_asking')
            # Native ask_choice returns a label, not an authenticated responder ID.
            return dict(status='choice_suggested', recorded=False, choice=answer,
                        owner_command=f'/media-scout decide-repo {decision_id} {answer}', publication_authorized=False)
        result = dict(status='owner_choice_recorded', proposal_id=decision_id, choice_id=key,
                      choice=selected, scope=_scope(decision))
        if not fresh(decision):
            return policy.blocked('repository_sample_changed_or_expired')
        db.execute('INSERT INTO scout_decisions(id,receipt_id,result) VALUES(?,?,?)',
                   (key, decision['receipt_id'], policy._json(result)))
        db.commit()
        return {**_public(result), 'reused': False}
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError, sqlite3.Error):
        return policy.blocked('repository_question_storage_or_picker_unavailable')
    finally:
        if db.in_transaction:
            db.rollback()
