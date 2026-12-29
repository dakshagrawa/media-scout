"""Model-free media commands for an explicitly configured native Discord thread."""
from contextlib import closing
import re

from .sources import extract_one_source

RECEIPT = re.compile(r'[0-9a-f]{32}')
MESSAGE = re.compile(r'[1-9][0-9]{0,19}')


def command(raw_args, source, session_key, config, open_db, root, capture, *, read_policy, dispatch=None):
    from gateway.session import SessionSource
    from gateway.session_context import bound_session_env
    from . import policy

    def blocked(reason):
        return dict(status='blocked', reason=reason)

    if config('allow_discord_intake_commands', False) is not True:
        return blocked('discord_intake_commands_disabled')
    if not isinstance(source, SessionSource) or source.is_bot or source.delivered_via_upstream_relay:
        return blocked('trusted_discord_owner_thread_required')
    owner, guild, parent, thread = (config(name, '') for name in
                                    ('owner_id', 'guild_id', 'parent_channel_id', 'intake_thread_id'))
    if (not all(isinstance(v, str) and MESSAGE.fullmatch(v) for v in (owner, guild, parent, thread))
            or not isinstance(session_key, str) or not 0 < len(session_key) <= 512
            or getattr(source.platform, 'value', None) != 'discord' or source.user_id != owner
            or source.scope_id != guild or source.parent_chat_id != parent or source.chat_id != thread
            or source.thread_id != thread or source.chat_type != 'thread'):
        return blocked('trusted_discord_owner_thread_required')
    env = dict(PLATFORM='discord', USER_ID=owner, ACTOR_ID=owner, SCOPE_ID=guild, PARENT_CHAT_ID=parent,
               CHAT_ID=thread, THREAD_ID=thread, KEY=session_key, CHAT_TYPE='thread')

    def admitted():
        return (config('allow_discord_intake_commands', False) is True
                and all(config(k, '') == v for k, v in (('owner_id', owner), ('guild_id', guild),
                        ('parent_channel_id', parent), ('intake_thread_id', thread)))
                and all(bound_session_env(f'HERMES_SESSION_{k}') == v for k, v in env.items()))

    if not admitted():
        return blocked('trusted_discord_owner_thread_required')
    if not policy.intake_adapter_selected(read_policy, 'discord'):
        return blocked('intake_adapter_paused')

    def authorized():
        return admitted() and policy.intake_adapter_selected(read_policy, 'discord')

    if raw_args == 'check':
        return dict(status='intake_route_verified', platform='discord', delivery='native_command_reply_unverified')
    op, _, arg = raw_args.partition(' ') if isinstance(raw_args, str) and len(raw_args) <= 2048 else ('', '', '')
    origin = ('discord', guild, parent, thread, thread, session_key)

    def bound_receipt(db, receipt):
        return db.execute('''SELECT r.media_id,r.source_url FROM receipts r
            JOIN catalog_meta b ON b.key='owner_id' AND b.value=r.owner_id
            WHERE r.receipt_id=? AND r.owner_id=? AND r.platform=? AND r.guild_id=? AND r.parent_channel_id=?
            AND r.chat_id=? AND r.thread_id=? AND r.session_key=? AND r.chat_type='thread' ''',
                          (receipt, owner, *origin)).fetchone()

    def public_policy(kind):
        return policy.public_acquisition_allowed(config, read_policy, kind)

    def can_extract():
        return authorized() and config('allow_local_extraction', False) is True

    if op in {'result', 'excerpt'}:
        from . import local_preview, outcome, text_excerpt

        receipt_id, digest, page = text_excerpt.arguments(arg, allow_page=op == 'excerpt')
        if not RECEIPT.fullmatch(receipt_id) or not policy.HEX.fullmatch(digest):
            suffix = ' [PDF page 1-3]' if op == 'excerpt' else ''
            return blocked(f'usage: /media-scout {op} <receipt_id> <extraction_sha256>{suffix}')
        unavailable = 'receipt_not_available_in_this_thread'
        catalog = outcome._existing_catalog()
        if catalog is None:
            return blocked(unavailable)
        with outcome._connect(catalog, 'ro') as db:
            db.execute('BEGIN')
            row = bound_receipt(db, receipt_id)
            if not row or not authorized():
                return blocked(unavailable)
            media, url = row
            try:
                if not re.fullmatch(r'[0-9a-f]{24}', media):
                    return blocked('extraction_bundle_unavailable')
                kind = local_preview._public_source(url)[0]
                if not can_extract() or not public_policy(kind):
                    return blocked('public_acquisition_disabled')
                if op == 'excerpt':
                    view = text_excerpt.render(db, catalog.parent, owner, origin, media, receipt_id, digest, kind, page)
                    return view if can_extract() and public_policy(kind) else blocked('public_acquisition_disabled')
                verified = local_preview.verified_link(db, catalog.parent, owner, origin, media,
                                                       receipt_id, digest, public_only=True)
            except (local_preview.Blocked, ValueError, TypeError):
                return blocked('extraction_bundle_unavailable')
            if not can_extract() or not public_policy(kind):
                return blocked('public_acquisition_disabled')
            method = verified['method']
            if method not in ('local_sandboxed_ffmpeg', 'static_html_text', 'poppler_text_layer',
                              'public_image_local_preview', 'local_ordered_images'):
                return blocked('extraction_bundle_unavailable')
            return dict(status='partial', receipt_id=receipt_id, extraction_sha256=digest, method=method,
                        delivery='native_command_reply_unverified')
    if op in {'outcome', 'explain', 'hold-status', 'review-packet'}:
        from . import outcome

        receipt_id, _, decision_id = arg.partition(' ')
        if not RECEIPT.fullmatch(receipt_id) or not policy.HEX.fullmatch(decision_id):
            return blocked(f'usage: /media-scout {op} <receipt_id> <decision_id>')
        if op == 'hold-status':
            return outcome.hold_status(receipt_id, decision_id, owner, origin, config, read_policy, authorized, dispatch)
        if op == 'review-packet':
            from . import _owner_intent_overrides_review
            return outcome.review_packet(receipt_id, decision_id, owner, origin, config, read_policy,
                                         authorized, _owner_intent_overrides_review)
        return outcome.read(receipt_id, decision_id, owner, origin, config, read_policy, authorized,
                            explain=op == 'explain')
    if op == 'feedback':
        from . import outcome

        parts = arg.split(' ')
        if (len(parts) not in (2, 4) or not RECEIPT.fullmatch(parts[0])
                or not policy.HEX.fullmatch(parts[1]) or (len(parts) == 4 and (
                    not re.fullmatch(r'0|[1-9][0-9]{0,9}', parts[2]) or parts[3] not in outcome.RATINGS))):
            return blocked('usage: /media-scout feedback <receipt_id> <decision_id> [<revision> useful|not-useful|reset]')
        edit = (int(parts[2]), parts[3]) if len(parts) == 4 else None
        message = source.message_id

        def feedback_authorized():
            return authorized() and (edit is None or (isinstance(message, str) and MESSAGE.fullmatch(message)
                             and bound_session_env('HERMES_SESSION_MESSAGE_ID') == message))

        if not feedback_authorized():
            return blocked('discord_feedback_requires_message_backed_command')
        return outcome.feedback(*parts[:2], owner, origin, config, read_policy, feedback_authorized, edit=edit)
    if op == 'submit':
        message = source.message_id
        if not isinstance(message, str) or not MESSAGE.fullmatch(message) or bound_session_env('HERMES_SESSION_MESSAGE_ID') != message:
            return blocked('discord_submit_requires_message_backed_command')
        allow_web = config('allow_web_links', True) is True
        found = extract_one_source(arg, allow_web)
        if not found:
            return blocked('one_supported_source_required')
        with closing(open_db()) as db:
            if not authorized():
                return blocked('trusted_discord_owner_thread_required')
            row = capture(db, message, {**source.to_dict(), 'session_key': session_key}, found.original_url, arg,
                          allow_web_links=allow_web)
        if row is None:
            return blocked('receipt_binding_conflict')
        return dict(status='captured', **row, source_platform=found.platform, extraction='not_run')
    timeline = op == 'extract' and arg.endswith(' timeline')
    if timeline:
        arg = arg.removesuffix(' timeline')
    if op not in {'receipt', 'extract'} or not RECEIPT.fullmatch(arg):
        return blocked('usage: /media-scout check | submit <url> | receipt <id> | extract <id> [timeline] | result <receipt_id> <extraction_sha256>')
    if op == 'receipt':
        from . import outcome

        catalog = outcome._existing_catalog()
        unavailable = 'receipt_not_available_in_this_thread'
        if catalog is None:
            return blocked(unavailable)
        with outcome._connect(catalog, 'ro') as db:
            db.execute('BEGIN')
            row = bound_receipt(db, arg)
            if not row or not authorized():
                return blocked(unavailable)
            return dict(status='found', receipt_id=arg, media_id=row[0], source_url=row[1])
    with closing(open_db()) as db:
        row = bound_receipt(db, arg)
        if not row or not authorized():
            return blocked('receipt_not_available_in_this_thread')
        from . import local_preview

        result = local_preview.extract(db, root(), {'receipt_id': arg, 'sample_timeline': timeline}, owner, origin, can_extract,
                                       public=True, public_policy=public_policy)
        if result['status'] != 'partial':
            return blocked(result.get('reason', 'public_extraction_unavailable'))
        return {k: result[k] for k in ('status', 'receipt_id', 'media_id', 'coverage', 'reused', 'acquisition',
                                       'extraction_sha256')}
