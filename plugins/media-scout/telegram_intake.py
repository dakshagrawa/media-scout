"""Telegram threadless DM intake through the native, typed slash-command context."""
from contextlib import closing
import re
import json
import sqlite3


from .sources import extract_one_source

ID = re.compile(r'[1-9][0-9]{0,19}')
RECEIPT = re.compile(r'[0-9a-f]{32}')



def command(raw_args, source, session_key, config, open_db, data_root, capture, *, read_policy):
    from gateway.config import Platform
    from gateway.session import SessionSource
    from gateway.session_context import bound_session_env
    from . import policy

    def blocked(reason):
        return {'status': 'blocked', 'reason': reason}

    owner = config('owner_id', '')
    sender = config('telegram_owner_id', '')
    bot = config('telegram_bot_id', '')
    if (config('allow_telegram_intake', False) is not True or not isinstance(owner, str)
            or not 0 < len(owner) <= 128 or not all(isinstance(v, str) and ID.fullmatch(v) for v in (sender, bot))
            or sender == bot):
        return blocked('telegram_intake_not_configured')
    if (not isinstance(source, SessionSource) or source.platform != Platform.TELEGRAM
            or source.chat_type != 'dm' or source.is_bot or source.chat_id != sender or source.user_id != sender
            or source.scope_id or source.parent_chat_id or source.thread_id
            or source.delivered_via_upstream_relay or not isinstance(source.message_id, str)
            or not ID.fullmatch(source.message_id) or not isinstance(session_key, str) or not session_key
            or len(session_key) > 512):
        return blocked('trusted_telegram_dm_required')
    native_vars = {'PLATFORM': 'telegram', 'CHAT_TYPE': 'dm', 'USER_ID': sender, 'ACTOR_ID': sender,
                   'CHAT_ID': sender, 'THREAD_ID': '', 'SCOPE_ID': '', 'PARENT_CHAT_ID': '',
                   'MESSAGE_ID': source.message_id, 'KEY': session_key}
    if any(bound_session_env('HERMES_SESSION_' + key) != value for key, value in native_vars.items()):
        return blocked('trusted_telegram_dm_required')
    # The current SDK stamps the receiving adapter on its native SessionSource.
    # Only its cached public bot identity is used: no token access or API request.
    # Missing/incompatible SDK metadata cannot fall back to a caller-supplied bot ID.
    try:
        adapter = source._transport_adapter_ref() if source._transport_adapter_ref is not None else None
        if adapter is None or adapter.platform != Platform.TELEGRAM or str(adapter._bot.id) != bot:
            return blocked('telegram_receiving_bot_not_authorized')
    except (AttributeError, RuntimeError, TypeError):
        return blocked('telegram_receiving_bot_not_authorized')

    def adapter_selected():
        return policy.intake_adapter_selected(read_policy, 'telegram')

    if not adapter_selected():
        return blocked('intake_adapter_paused')

    def admitted():
        try:
            return (config('allow_telegram_intake', False) is True and adapter_selected()
                    and config('owner_id', '') == owner and config('telegram_owner_id', '') == sender
                    and config('telegram_bot_id', '') == bot and adapter.platform == Platform.TELEGRAM and str(adapter._bot.id) == bot
                    and all(bound_session_env('HERMES_SESSION_' + key) == value for key, value in native_vars.items()))
        except (AttributeError, RuntimeError, TypeError):
            return False

    if raw_args == 'check':
        return dict(status='intake_route_verified', platform='telegram', delivery='native_command_reply_unverified')
    operation, _, arg = raw_args.partition(' ') if isinstance(raw_args, str) and len(raw_args) <= 2048 else ('', '', '')

    def bound_receipt(db, receipt):
        row = db.execute('''SELECT r.media_id,r.source_url,r.message_id FROM receipts r
            JOIN catalog_meta b ON b.key='owner_id' AND b.value=r.owner_id
            WHERE r.receipt_id=? AND r.platform='telegram' AND r.owner_id=? AND r.guild_id=?
            AND r.chat_id=? AND r.session_key=? AND r.chat_type='dm' AND r.thread_id='' AND r.parent_channel_id=''
            AND typeof(r.media_id)='text' AND length(CAST(r.media_id AS BLOB))=24
            AND typeof(r.source_url)='text' AND length(CAST(r.source_url AS BLOB))<=4096
            AND typeof(r.message_id)='text' AND length(CAST(r.message_id AS BLOB))<=100 ''',
            (receipt, owner, bot, sender, session_key)).fetchone()
        return row if row and re.fullmatch(rf'tg1:{bot}:{sender}:[1-9][0-9]{{0,19}}', row[2]) else None

    if operation in {'propose', 'outcome'}:
        from . import local_preview, outcome, _owner_intent_overrides_review

        parts = arg.split(' ')
        if (len(parts) != (3 if operation == 'propose' else 2)
                or not RECEIPT.fullmatch(parts[0]) or not policy.HEX.fullmatch(parts[1])
                or (operation == 'propose' and parts[2] not in {'reference', 'defer'})):
            return blocked('invalid_exact_proposal_arguments')
        receipt = parts[0]
        catalog = outcome._existing_catalog()
        if catalog is None:
            return blocked('receipt_not_available_in_this_dm')
        try:
            active = policy.snapshot(read_policy())
            origin = ('telegram', bot, '', sender, '', session_key)
            with outcome._connect(catalog, 'rw' if operation == 'propose' else 'ro') as db:
                db.execute('BEGIN IMMEDIATE' if operation == 'propose' else 'BEGIN')

                def verified(digest):
                    row = bound_receipt(db, receipt)
                    intent = db.execute('''SELECT source_text FROM receipts WHERE receipt_id=?
                        AND typeof(source_text)='text' AND length(CAST(source_text AS BLOB))<=64000
                        AND length(source_text)<=16000 AND instr(source_text,char(0))=0''', (receipt,)).fetchone()
                    if (not row or not intent or not re.fullmatch(r'[0-9a-f]{24}', row[0])
                            or _owner_intent_overrides_review(intent[0]) or not admitted()
                            or outcome._existing_catalog() != catalog or policy.snapshot(read_policy()) != active):
                        return False
                    kind = local_preview._public_source(row[1])[0]
                    if (config('allow_local_extraction', False) is not True
                            or not policy.public_acquisition_allowed(config, read_policy, kind)):
                        return False
                    if db.execute('''SELECT 1 FROM cache_files WHERE media_id=? AND sha256=? AND kind='cache'
                            AND (typeof(path)!='text' OR length(CAST(path AS BLOB))>4096
                                 OR instr(path,char(0))!=0) LIMIT 1''', (row[0], digest)).fetchone():
                        return False
                    local_preview.verified_link(db, catalog.parent, owner, origin, row[0], receipt, digest, public_only=True)
                    return (admitted() and config('allow_local_extraction', False) is True
                            and policy.public_acquisition_allowed(config, read_policy, kind)
                            and policy.snapshot(read_policy()) == active and outcome._existing_catalog() == catalog)

                if operation == 'propose':
                    digest, candidate = parts[1:]
                    decision = policy._hash(['telegram_owner_selection_v1', receipt, digest, active['revision'], candidate])
                else:
                    decision = parts[1]
                    digest = candidate = None
                if operation == 'propose':
                    if not verified(digest):
                        return blocked('decision_or_evidence_not_current')
                    db.execute('''CREATE TABLE IF NOT EXISTS scout_decisions (
                        id TEXT PRIMARY KEY, receipt_id TEXT NOT NULL, result TEXT NOT NULL)''')
                if not outcome._has_table(db, 'scout_decisions'):
                    return blocked('decision_not_available_for_receipt')
                saved = db.execute('''SELECT CASE WHEN typeof(result)='text' AND length(result)<=4096
                    AND length(CAST(result AS BLOB))<=4096 AND instr(result,char(0))=0 THEN result END
                    FROM scout_decisions WHERE id=? AND receipt_id=?''', (decision, receipt)).fetchone()
                if operation == 'outcome':
                    if not saved or not saved[0]:
                        return blocked('decision_not_available_for_receipt')
                    parsed = json.loads(saved[0])
                    if not isinstance(parsed, dict):
                        return blocked('decision_or_evidence_not_current')
                    digest, candidate = parsed.get('extraction_sha256'), parsed.get('candidate')
                    if (not isinstance(digest, str) or not policy.HEX.fullmatch(digest)
                            or candidate not in {'reference', 'defer'}):
                        return blocked('decision_or_evidence_not_current')
                expected_id = policy._hash(['telegram_owner_selection_v1', receipt, digest, active['revision'], candidate])
                result = dict(status='recorded', receipt_id=receipt, decision_id=expected_id,
                              extraction_sha256=digest, policy_revision=active['revision'], coverage='partial',
                              assessment_origin='telegram_owner_selection_v1', candidate=candidate,
                              proposal_only=True, executed=False, delivery='native_command_reply_unverified')
                if decision != expected_id or (saved and saved[0] != policy._json(result)):
                    return blocked('decision_or_evidence_not_current')
                if operation == 'propose' and not saved:
                    if db.execute('SELECT COUNT(*) FROM scout_decisions WHERE receipt_id=?', (receipt,)).fetchone()[0] >= 32:
                        return blocked('receipt_decision_limit')
                    db.execute('INSERT INTO scout_decisions(id,receipt_id,result) VALUES(?,?,?)',
                               (decision, receipt, policy._json(result)))
                if not verified(digest):
                    return blocked('decision_or_evidence_not_current')
                if operation == 'propose':
                    db.commit()
                return result
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError, RecursionError,
                sqlite3.Error, local_preview.Blocked):
            return blocked('decision_or_evidence_not_current')

    if operation in {'result', 'excerpt'}:
        from . import local_preview, outcome, text_excerpt

        receipt, digest, page = text_excerpt.arguments(arg, allow_page=operation == 'excerpt')
        if not RECEIPT.fullmatch(receipt) or not policy.HEX.fullmatch(digest):
            suffix = ' [PDF page 1-3]' if operation == 'excerpt' else ''
            return blocked(f'usage: /media_scout {operation} <receipt_id> <extraction_sha256>{suffix}')
        catalog = outcome._existing_catalog()
        unavailable = 'receipt_not_available_in_this_dm'
        if catalog is None:
            return blocked(unavailable)
        with outcome._connect(catalog, 'ro') as db:
            db.execute('BEGIN')
            row = bound_receipt(db, receipt)
            if not row or not admitted():
                return blocked(unavailable)
            media, url = row[:2]
            if not re.fullmatch(r'[0-9a-f]{24}', media):
                return blocked('extraction_bundle_unavailable')
            kind = local_preview._public_source(url)[0]

            def readable():
                return (admitted() and config('allow_local_extraction', False) is True
                        and policy.public_acquisition_allowed(config, read_policy, kind))

            if not readable():
                return blocked('public_acquisition_disabled')
            try:
                origin = ('telegram', bot, '', sender, '', session_key)
                if operation == 'excerpt':
                    view = text_excerpt.render(db, catalog.parent, owner, origin, media, receipt, digest, kind, page)
                    return view if readable() else blocked('public_acquisition_disabled')
                verified = local_preview.verified_link(db, catalog.parent, owner,
                    origin, media, receipt, digest, public_only=True)
            except local_preview.Blocked:
                return blocked('extraction_bundle_unavailable')
            if not readable():
                return blocked('public_acquisition_disabled')
            method = verified['method']

            if method not in {'local_sandboxed_ffmpeg', 'static_html_text', 'poppler_text_layer',
                              'public_image_local_preview', 'local_ordered_images'}:
                return blocked('extraction_bundle_unavailable')
            return dict(status='partial', receipt_id=receipt, extraction_sha256=digest, method=method,
                        delivery='native_command_reply_unverified')
    if operation == 'submit':
        allow_web = config('allow_web_links', True) is True
        found = extract_one_source(arg, allow_web)
        if not found:
            return blocked('one_supported_source_required')
        # Existing Discord message IDs and origin tuples are untouched. Telegram
        # message IDs are only unique within a bot/chat, never across adapters.
        scoped_message = f'tg1:{bot}:{sender}:{source.message_id}'
        envelope = dict(platform='telegram', user_id=owner, scope_id=bot, parent_chat_id='',
                        chat_id=sender, thread_id='', session_key=session_key, chat_type='dm')
        with closing(open_db()) as db:
            if not admitted():
                return blocked('telegram_intake_authorization_changed')
            row = capture(db, scoped_message, envelope, found.original_url, arg, allow_web_links=allow_web)
        if row is None:
            return blocked('receipt_binding_conflict')
        return {'status': 'captured', **row, 'source_platform': found.platform,
                'extraction': 'not_run', 'delivery': 'native_command_reply_unverified'}
    timeline = operation == 'extract' and arg.endswith(' timeline')
    if timeline:
        arg = arg.removesuffix(' timeline')
    if operation == 'receipt' and RECEIPT.fullmatch(arg):
        from . import outcome

        catalog = outcome._existing_catalog()
        unavailable = 'receipt_not_available_in_this_dm'
        if catalog is None:
            return blocked(unavailable)
        with outcome._connect(catalog, 'ro') as db:
            db.execute('BEGIN')
            row = bound_receipt(db, arg)
            if not row or not admitted():
                return blocked(unavailable)
            return {'status': 'found', 'receipt_id': arg, 'media_id': row[0], 'source_url': row[1],
                    'origin_message_id': row[2].rsplit(':', 1)[1], 'delivery': 'native_command_reply_unverified'}
    if operation == 'extract' and RECEIPT.fullmatch(arg):
        with closing(open_db()) as db:
            row = bound_receipt(db, arg)
            if not row:
                return blocked('receipt_not_available_in_this_dm')
            if not admitted():
                return blocked('telegram_intake_authorization_changed')
            if operation == 'extract':
                from . import local_preview

                def authorized():
                    return admitted() and config('allow_local_extraction', False) is True

                def public_policy(kind):
                    return policy.public_acquisition_allowed(config, read_policy, kind)

                origin = ('telegram', bot, '', sender, '', session_key)
                # Reuse the same receipt and acquisition boundary as the agent tool.
                # Do not forward private file paths or model output in the command response.
                result = local_preview.extract(db, data_root(), {'receipt_id': arg, 'sample_timeline': timeline}, owner, origin,
                                               authorized, public=True, public_policy=public_policy)
                if result['status'] != 'partial':
                    return result
                fields = ('status', 'receipt_id', 'media_id', 'source_url', 'coverage', 'reused', 'acquisition', 'extraction_sha256')
                return {**{key: result[key] for key in fields}, 'delivery': 'native_command_reply_unverified'}
    return blocked('usage: /media_scout check | submit <url> | receipt <id> | extract <id> [timeline] | result or excerpt <id> <extraction_sha256>')
