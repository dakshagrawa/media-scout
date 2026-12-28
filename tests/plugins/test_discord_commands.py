"""Deterministic Discord command intake, with origin and revocation controls."""
from contextlib import closing
from dataclasses import dataclass, replace
import importlib
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

from test_media_scout_core import load_module


def test_discord_submit_receipt_extract_are_explicit_and_bound(monkeypatch, tmp_path):
    plugin = load_module(monkeypatch, tmp_path)
    monkeypatch.setitem(sys.modules, 'hermes_constants', SimpleNamespace(get_hermes_home=lambda: tmp_path))
    scope = dict(PLATFORM='discord', USER_ID='111', ACTOR_ID='111', SCOPE_ID='222', PARENT_CHAT_ID='333',
                 CHAT_ID='444', THREAD_ID='444', KEY='s', MESSAGE_ID='555', CHAT_TYPE='thread')

    class Source(SimpleNamespace):
        def to_dict(self):
            return dict(platform='discord', user_id=self.user_id, scope_id=self.scope_id,
                        parent_chat_id=self.parent_chat_id, chat_id=self.chat_id, thread_id=self.thread_id,
                        message_id=self.message_id, chat_type=self.chat_type)

    monkeypatch.setitem(sys.modules, 'gateway.session', SimpleNamespace(SessionSource=Source))
    monkeypatch.setitem(sys.modules, 'gateway.session_context', SimpleNamespace(
        bound_session_env=lambda key: scope.get(key.removeprefix('HERMES_SESSION_'), '')))
    source = Source(platform=SimpleNamespace(value='discord'), user_id='111', is_bot=False,
                    delivered_via_upstream_relay=False, scope_id='222', parent_chat_id='333',
                    chat_id='444', thread_id='444', chat_type='thread', message_id='555')
    settings: dict[str, object] = dict(owner_id='111', guild_id='222', parent_channel_id='333', intake_thread_id='444',
                    allow_local_extraction=True, allow_public_articles=True, allow_discord_intake_commands=False)
    ctx = SimpleNamespace(get_config=settings.get)
    url = 'https://example.org/fixture.html'
    transport = importlib.import_module(f'{plugin.__name__}.public_video')
    sent = []

    def fetch(target, **kw):
        assert target == url and kw['media_types'] == {b'text/html'}
        sent.append(target)
        return b'<html><body><article><p>Useful fixture evidence for the owner to inspect.</p></article></body></html>'

    monkeypatch.setattr(transport, 'request', fetch)

    def call(args, who=source):
        return json.loads(plugin._command(ctx, args, source=who, session_key='s'))

    submit = f'submit {url}'
    assert call(submit) == dict(status='blocked', reason='discord_intake_commands_disabled')
    settings['allow_discord_intake_commands'] = True
    assert call('check')['status'] == 'intake_route_verified'
    assert call('receipt ' + '0' * 32) == dict(status='blocked', reason='receipt_not_available_in_this_thread')
    assert not (tmp_path / 'plugin-data' / 'media-scout' / 'data.db').exists()
    assert call(submit, source.to_dict())['status'] == 'blocked'
    scope['ACTOR_ID'] = '999'
    assert call(submit)['status'] == 'blocked'
    scope['ACTOR_ID'] = '111'
    source.is_bot = True
    assert call(submit)['status'] == 'blocked'
    source.is_bot = False
    source.delivered_via_upstream_relay = True
    assert call(submit)['status'] == 'blocked'
    source.delivered_via_upstream_relay = False
    scope['MESSAGE_ID'] = '556'
    assert call(submit)['reason'] == 'discord_submit_requires_message_backed_command'
    scope['MESSAGE_ID'] = '555'
    assert call(f'{submit} https://example.org/other.html')['reason'] == 'one_supported_source_required'
    assert call('extract ' + '0' * 32)['status'] == 'blocked' and not sent
    capture = call(submit)
    assert capture['status'] == 'captured' and capture['extraction'] == 'not_run'
    receipt = capture['receipt_id']
    assert call(submit) == capture and not sent
    catalog = tmp_path / 'plugin-data' / 'media-scout' / 'data.db'
    before_receipt = catalog.read_bytes()
    outcome = importlib.import_module(f'{plugin.__name__}.outcome')
    connect = outcome._connect
    from contextlib import contextmanager
    with monkeypatch.context() as patch:
        def forbid_open():
            raise AssertionError('receipt must not open a writable database')
        patch.setattr(plugin, '_db', forbid_open)
        assert call(f'receipt {receipt}') == dict(status='found', receipt_id=receipt,
                                                  media_id=capture['media_id'], source_url=url)
        scope['KEY'] = 'other'
        assert json.loads(plugin._command(ctx, f'receipt {receipt}', source=source, session_key='other')) == dict(
            status='blocked', reason='receipt_not_available_in_this_thread')
        scope['KEY'] = 's'

        @contextmanager
        def revoke_during_query(path, mode):
            with connect(path, mode) as db:
                db.set_trace_callback(lambda sql: scope.update(ACTOR_ID='999') if 'SELECT r.media_id' in sql else None)
                yield db
        patch.setattr(outcome, '_connect', revoke_during_query)
        assert call(f'receipt {receipt}') == dict(status='blocked', reason='receipt_not_available_in_this_thread')
        scope['ACTOR_ID'] = '111'
    assert catalog.read_bytes() == before_receipt and not sent
    scope['THREAD_ID'] = 'different'
    assert call(f'extract {receipt}')['status'] == 'blocked' and not sent
    scope['THREAD_ID'] = '444'
    extracted = call(f'extract {receipt}')
    assert extracted['status'] == 'partial' and sent == [url], extracted
    assert extracted['receipt_id'] == receipt and 'artifact' not in extracted and 'article' not in extracted
    assert call(f'extract {receipt}') == {**extracted, 'reused': True} and sent == [url]
    excerpt = f"excerpt {receipt} {extracted['extraction_sha256']}"
    before = (plugin._data_root() / 'data.db').read_bytes()
    view = call(excerpt)
    assert view['status'] == 'partial' and view['trust'] == 'unverified_source_text', view
    assert view['excerpt'] == 'Useful fixture evidence for the owner to inspect'
    assert call(excerpt + ' 1')['reason'] == 'article_excerpt_does_not_take_page'
    assert (plugin._data_root() / 'data.db').read_bytes() == before and sent == [url]
    settings['behavior_policy'] = dict(version=1, public_source_lanes=[])
    assert call(f'extract {receipt}')['reason'] == 'public_acquisition_disabled' and sent == [url]
    settings['behavior_policy'] = dict(version=1, public_source_lanes=['article'])
    assert call(f'extract {receipt}') == {**extracted, 'reused': True} and sent == [url]
    settings['allow_public_articles'] = False
    assert call(f'extract {receipt}')['reason'] == 'public_acquisition_disabled' and sent == [url]
    settings['allow_public_articles'] = True
    assert call(f'extract {receipt} timeline')['reason'] == 'timeline_requires_direct_public_mp4' and sent == [url]
    settings['allow_discord_intake_commands'] = False
    assert call(f'receipt {receipt}')['status'] == 'blocked'
    with closing(plugin._db()) as db:
        assert db.execute('SELECT COUNT(*) FROM receipts').fetchone() == (1,)
        assert db.execute('SELECT COUNT(*) FROM reviews').fetchone() == (0,)


def test_outcome_reports_exact_saved_proposal_without_executing_it(monkeypatch, tmp_path):
    plugin = load_module(monkeypatch, tmp_path)
    monkeypatch.setitem(sys.modules, 'hermes_constants', SimpleNamespace(get_hermes_home=lambda: tmp_path))

    @dataclass
    class Source:
        user_id: str = '111'
        is_bot: bool = False
        delivered_via_upstream_relay: bool = False
        scope_id: str = '222'
        parent_chat_id: str = '333'
        chat_id: str = '444'
        thread_id: str = '444'
        chat_type: str = 'thread'
        message_id: str = '555'
        platform = SimpleNamespace(value='discord')

        def to_dict(self):
            return {**vars(self), 'platform': 'discord'}

    source = Source()
    origin = ('discord', '222', '333', '444', '444', 's')
    scope = dict(PLATFORM='discord', USER_ID='111', ACTOR_ID='111', SCOPE_ID='222', PARENT_CHAT_ID='333',
                 CHAT_ID='444', THREAD_ID='444', KEY='s', MESSAGE_ID='555', CHAT_TYPE='thread')
    monkeypatch.setitem(sys.modules, 'gateway.session', SimpleNamespace(SessionSource=Source))
    monkeypatch.setitem(sys.modules, 'gateway.session_context', SimpleNamespace(
        bound_session_env=lambda key: scope.get(key.removeprefix('HERMES_SESSION_'), '')))
    raw: dict[str, object] = dict(version=1, review_mode='candidate')
    settings = dict(owner_id='111', guild_id='222', parent_channel_id='333', intake_thread_id='444',
                    behavior_policy=raw, allow_discord_intake_commands=True, held_handoff_board='fixture')
    ctx = SimpleNamespace(get_config=settings.get)

    def call(args, who=source):
        return json.loads(plugin._command(ctx, args, source=who, session_key=scope['KEY']))

    root = tmp_path / 'plugin-data/media-scout'
    assert call(f"outcome {'0' * 32} {'0' * 64}") == dict(status='blocked', reason='receipt_not_available_in_this_thread')
    assert not root.exists()
    policy = importlib.import_module(f'{plugin.__name__}.policy')
    item_source = dict(source.to_dict(), session_key='s')
    with closing(plugin._db()) as db:
        receipt = plugin.capture_receipt(db, '555', item_source, 'https://example.org/fixture.html')
        other = plugin.capture_receipt(db, '556', item_source, 'https://example.org/fixture.html')
        media = receipt['media_id']
        token = plugin.claim(db, media, source.user_id)['claim_token']
        text = 'Private synthetic evidence is not a messaging response.'
        saved = plugin.save_evidence(db, media, token, text,
            dict(kind='text', audio=0, visual=0, pictures=0, times=[], observations=text,
                 has_media=False, text_content=[text], text_segments=1), 'complete')
        current = lambda: policy.snapshot(raw)
        args = dict(receipt_id=receipt['receipt_id'], evidence_sha256=saved['evidence_hash'],
                    policy_revision=current()['revision'])
        assessment = dict(relevance='relevant', overlap='unknown', requested_outcomes=['reference'],
                          material_question='Untrusted @everyone text must not be forwarded.')
        proposed = policy.triage(db, root, source.user_id, origin, dict(args, assessment=assessment),
                                current, lambda _: False, lambda: None)
        assert proposed['status'] == 'recorded', proposed
        no_action = policy.triage(db, root, source.user_id, origin,
                      dict(args, assessment=dict(assessment, relevance='irrelevant')),
                      current, lambda _: False, lambda: None)
        db.execute('CREATE TABLE scout_review_holds (decision_id TEXT PRIMARY KEY, board TEXT, task_id TEXT)')
        db.execute('INSERT INTO scout_review_holds VALUES(?,?,?)', (proposed['decision_id'], 'fixture', ''))
        db.commit()

    packet_cmd = f"review-packet {receipt['receipt_id']} {proposed['decision_id']}"
    packet = call(packet_cmd)
    assert packet['status'] == 'preview', packet
    assert packet['receipt_id'] == receipt['receipt_id'] and packet['decision_id'] == proposed['decision_id']
    assert packet['evidence_sha256'] == saved['evidence_hash'] and packet['coverage'] == 'complete'
    assert packet['permitted_effects'] == [] and packet['delivery'] == 'native_command_reply_unverified'
    assert '@' not in json.dumps(packet) and 'https://' not in json.dumps(packet)
    assert packet['summary']['trust'] == 'unverified' and packet['question']['trust'] == 'untrusted'
    assert len(packet['summary']['text']) <= 480 and len(packet['question']['text']) <= 240
    assert packet['reason'] == 'reported_material_uncertainty_no_dispatch'
    assert call(f"review-packet {receipt['receipt_id']} {no_action['decision_id']}")['status'] == 'blocked'
    assert call(f"review-packet {other['receipt_id']} {proposed['decision_id']}")['status'] == 'blocked'
    assert call(packet_cmd, replace(source, is_bot=True))['status'] == 'blocked'
    scope['KEY'] = 'other'
    assert call(packet_cmd)['status'] == 'blocked'
    scope['KEY'] = 's'
    raw['review_mode'] = 'off'
    assert call(packet_cmd)['status'] == 'blocked'
    raw['review_mode'] = 'candidate'
    raw['intake_adapters'] = []
    assert call(packet_cmd)['status'] == 'blocked'
    del raw['intake_adapters']

    cmd = f"outcome {receipt['receipt_id']} {proposed['decision_id']}"
    before = (root / 'data.db').read_bytes()
    monkeypatch.setattr(plugin, '_db', lambda: (_ for _ in ()).throw(AssertionError('read-only command initialized catalog')))
    expected = dict(status='proposed', receipt_id=receipt['receipt_id'], decision_id=proposed['decision_id'],
                    packet_version=proposed['packet_version'], evidence_sha256=saved['evidence_hash'],
                    coverage='complete', outcomes=['reference', 'review_candidate'],
                    basis='saved_unverified_proposal', executed=False,
                    hold={'status': 'unconfirmed'}, delivery='native_command_reply_unverified')
    assert call(cmd) == expected
    assert call(cmd) == expected
    assert call(f"outcome {receipt['receipt_id']} {no_action['decision_id']}")['status'] == 'no_action'
    assert call(f"outcome {other['receipt_id']} {proposed['decision_id']}")['reason'] == 'decision_not_available_for_receipt'
    assert call(cmd, replace(source, is_bot=True))['status'] == 'blocked'
    scope['KEY'] = 'other'
    assert call(cmd)['reason'] == 'receipt_not_available_in_this_thread'
    scope['KEY'] = 's'
    raw['review_mode'] = 'off'
    assert call(cmd)['reason'] == 'decision_or_evidence_not_current'
    raw['review_mode'] = 'candidate'
    raw['intake_adapters'] = []
    assert call(cmd)['reason'] == 'intake_adapter_paused'
    del raw['intake_adapters']
    assert (root / 'data.db').read_bytes() == before
    assert call(packet_cmd) == packet
    assert (root / 'data.db').read_bytes() == before
    outcome = importlib.import_module(f'{plugin.__name__}.outcome')
    original_packet_text = outcome._packet_text
    def revoke(text, limit):
        result = original_packet_text(text, limit)
        raw['review_mode'] = 'off'
        return result
    with monkeypatch.context() as m:
        m.setattr(outcome, '_packet_text', revoke)
        assert call(packet_cmd)['status'] == 'blocked'
    raw['review_mode'] = 'candidate'

    hold_status = f"hold-status {receipt['receipt_id']} {proposed['decision_id']}"
    assert call(hold_status) == dict(status='unconfirmed', delivery='native_command_reply_unverified')
    assert call(f"hold-status {receipt['receipt_id']} {no_action['decision_id']}") == dict(
        status='not_recorded', delivery='native_command_reply_unverified')
    assert call(f"hold-status {other['receipt_id']} {proposed['decision_id']}")['reason'] == 'decision_not_available_for_receipt'
    assert (root / 'data.db').read_bytes() == before

    explain = f"explain {receipt['receipt_id']} {proposed['decision_id']}"
    explained = call(explain)
    assert explained == {**expected, 'rationale': [
        {'kind': 'reference', 'reason': 'scout_reported_relevant_reference', 'suggests_owner_input': False},
        {'kind': 'review_candidate', 'reason': 'reported_material_uncertainty_no_dispatch', 'suggests_owner_input': False},
    ]}, explained
    assert 'Untrusted' not in json.dumps(explained)
    assert call(explain, replace(source, is_bot=True))['status'] == 'blocked'
    assert (root / 'data.db').read_bytes() == before
    with closing(sqlite3.connect(root / 'data.db')) as db:
        summary_before = db.execute('SELECT summary FROM media WHERE media_id=?', (media,)).fetchone()[0]
        evidence_before = Path(saved['evidence_path']).read_bytes()
        with db:
            db.execute('UPDATE media SET summary=? WHERE media_id=?', ('Unbound summary', media))
        assert Path(saved['evidence_path']).read_bytes() == evidence_before
        assert call(packet_cmd)['status'] == 'blocked'
        with db:
            db.execute('UPDATE media SET summary=? WHERE media_id=?', (summary_before, media))
        assert call(packet_cmd) == packet
        source_before = db.execute('SELECT source_text FROM receipts WHERE receipt_id=?', (receipt['receipt_id'],)).fetchone()[0]
        invoked = []
        with monkeypatch.context() as m:
            m.setattr(plugin, '_owner_intent_overrides_review', lambda value: invoked.append(value) or False)
            for invalid in ('x' * 16001, sqlite3.Binary(b'not text'), 'x\x00' + 'x' * 16000):
                with db:
                    db.execute('UPDATE receipts SET source_text=? WHERE receipt_id=?', (invalid, receipt['receipt_id']))
                assert call(packet_cmd)['status'] == 'blocked'
                assert not invoked
            with db:
                db.execute('UPDATE receipts SET source_text=? WHERE receipt_id=?', (source_before, receipt['receipt_id']))
            for invalid in ('x' * 4001, sqlite3.Binary(b'not text')):
                with db:
                    db.execute('UPDATE media SET summary=? WHERE media_id=?', (invalid, media))
                assert call(packet_cmd)['status'] == 'blocked'
                assert not invoked
            with db:
                db.execute('UPDATE media SET summary=? WHERE media_id=?', (summary_before, media))
            for valid in ('', '   ', '😀' * 16000):
                with db:
                    db.execute('UPDATE receipts SET source_text=? WHERE receipt_id=?', (valid, receipt['receipt_id']))
                assert call(packet_cmd)['status'] == 'preview'
            with db:
                db.execute('UPDATE receipts SET source_text=? WHERE receipt_id=?', (source_before, receipt['receipt_id']))
        assert call(packet_cmd) == packet
        original = db.execute('SELECT result FROM scout_decisions WHERE id=?', (proposed['decision_id'],)).fetchone()[0]
        source_text = db.execute('SELECT source_text FROM receipts WHERE receipt_id=?', (receipt['receipt_id'],)).fetchone()[0]
        with db:
            db.execute('UPDATE receipts SET source_text=? WHERE receipt_id=?', ('local only', receipt['receipt_id']))
        assert call(packet_cmd)['status'] == 'blocked'
        with db:
            db.execute('UPDATE receipts SET source_text=? WHERE receipt_id=?', (source_text, receipt['receipt_id']))
        for changes in ({'assessment_origin': 'local_classifier_unqualified'},
                        {'outcomes': [dict(kind='reference', state='candidate', reason='scout_reported_relevant_reference')]},
                        {'outcomes': [dict(kind='repository_review_candidate', state='candidate', reason='repository_issue_review_no_dispatch')]},
                        {'packet_version': proposed['packet_version'] + 1}):
            altered = dict(json.loads(original), **changes)
            with db:
                db.execute('UPDATE scout_decisions SET result=? WHERE id=?', (json.dumps(altered), proposed['decision_id']))
            assert call(packet_cmd)['status'] == 'blocked'
        with db:
            db.execute('UPDATE scout_decisions SET result=? WHERE id=?', (original, proposed['decision_id']))
        damaged = json.loads(original)
        damaged['outcomes'][0]['reason'] = 'PRIVATE insult @everyone'
        damaged['outcomes'][1]['reason'] = 'scout_reported_relevant_reference'
        with db:
            db.execute('UPDATE scout_decisions SET result=? WHERE id=?', (json.dumps(damaged), proposed['decision_id']))
        view = call(explain)
        assert view['rationale'] == [{'kind': kind, 'reason': 'rationale_unavailable', 'suggests_owner_input': False}
                                     for kind in ('reference', 'review_candidate')], view
        assert 'PRIVATE' not in json.dumps(view)
        with db:
            db.execute('UPDATE scout_decisions SET result=? WHERE id=?', (original, proposed['decision_id']))

    before = (root / 'data.db').read_bytes()  # The deliberate tamper/restore changed SQLite's header.
    feedback = f"feedback {receipt['receipt_id']} {proposed['decision_id']}"
    assert call(feedback)['feedback'] == {'revision': 0, 'rating': None}
    assert (root / 'data.db').read_bytes() == before
    assert call(feedback + ' 0 approve')['status'] == 'blocked'
    assert call(feedback + ' 0 useful', replace(source, message_id='556'))['status'] == 'blocked'
    scope['KEY'] = 'other'
    assert call(feedback + ' 0 useful')['reason'] == 'receipt_not_available_in_this_thread'
    scope['KEY'] = 's'
    first = call(feedback + ' 0 useful')
    assert first['feedback'] == {'revision': 1, 'rating': 'useful'}
    assert first['authorizes_actions'] is False
    assert call(feedback + ' 0 useful')['reason'] == 'feedback_revision_changed'
    assert call(feedback)['feedback'] == first['feedback']
    assert call(cmd) == expected
    assert call(feedback + ' 1 not-useful')['feedback'] == {'revision': 2, 'rating': 'not-useful'}
    assert call(feedback + ' 2 reset')['feedback'] == {'revision': 3, 'rating': None}
    assert call(feedback + ' 0 useful')['reason'] == 'feedback_revision_changed'
    raw['review_mode'] = 'off'
    assert call(feedback + ' 3 useful')['reason'] == 'decision_or_evidence_not_current'
    raw['review_mode'] = 'candidate'
    assert call(feedback)['feedback'] == {'revision': 3, 'rating': None}
    Path(saved['evidence_path']).write_text('changed bytes')
    assert call(packet_cmd)['status'] == 'blocked'
    assert call(cmd)['reason'] == 'decision_or_evidence_not_current'
    assert call(feedback + ' 3 useful')['reason'] == 'decision_or_evidence_not_current'
