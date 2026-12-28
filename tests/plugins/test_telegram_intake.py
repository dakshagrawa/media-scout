from contextlib import closing
import importlib
import json
import sys
from types import ModuleType, SimpleNamespace

from test_media_scout_core import load_module


def telegram_fixture(monkeypatch, tmp_path):
    plugin = load_module(monkeypatch, tmp_path)
    monkeypatch.setitem(sys.modules, 'hermes_constants', SimpleNamespace(get_hermes_home=lambda: tmp_path))
    platform = SimpleNamespace(TELEGRAM='telegram')
    source_type = type('SessionSource', (SimpleNamespace,), {'to_dict': lambda self: {'platform': self.platform}})
    config = ModuleType('gateway.config')
    config.Platform = platform
    session = ModuleType('gateway.session')
    session.SessionSource = source_type
    env = ModuleType('gateway.session_context')
    live = {
        'PLATFORM': 'telegram', 'CHAT_TYPE': 'dm', 'USER_ID': '222', 'ACTOR_ID': '222', 'CHAT_ID': '222',
        'THREAD_ID': '', 'SCOPE_ID': '', 'PARENT_CHAT_ID': '', 'MESSAGE_ID': '555', 'KEY': 'agent:main:telegram:dm:222',
    }
    env.bound_session_env = lambda name: live.get(name.removeprefix('HERMES_SESSION_'), '')
    env.get_session_env = lambda name, default='': env.bound_session_env(name) or default
    for module in (config, session, env):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    receiver = SimpleNamespace(platform='telegram', _bot=SimpleNamespace(id=333))
    s = source_type(platform='telegram', chat_type='dm', chat_id='222', user_id='222', is_bot=False,
                    scope_id=None, parent_chat_id=None, thread_id=None, delivered_via_upstream_relay=False,
                    message_id='555', _transport_adapter_ref=lambda: receiver)
    settings = {'owner_id': '111', 'guild_id': '777', 'parent_channel_id': '888',
                'allow_telegram_intake': True, 'telegram_owner_id': '222', 'telegram_bot_id': '333'}
    ctx = SimpleNamespace(get_config=settings.get)
    def command(text, sender=s):
        return json.loads(plugin._command(ctx, text, sender, session_key=live['KEY']))

    return plugin, command, settings, live, receiver


def test_telegram_commands_keep_account_and_platform_receipts_separate(monkeypatch, tmp_path):
    plugin, command, settings, live, receiver = telegram_fixture(monkeypatch, tmp_path)
    assert command('check')['status'] == 'intake_route_verified'
    assert command('receipt ' + '0' * 32) == dict(status='blocked', reason='receipt_not_available_in_this_dm')
    assert not (tmp_path / 'plugin-data' / 'media-scout' / 'data.db').exists()
    url = 'https://instagram.com/p/AbC123/'
    with closing(plugin._db()) as db:
        old = plugin.capture_receipt(db, '555', {'platform': 'discord', 'user_id': '111'}, url)

    r = command('submit ' + url)
    assert r['status'] == 'captured' and r['media_id'] == old['media_id'] and r['receipt_id'] != old['receipt_id']
    assert command('submit ' + url) == r
    assert command('submit https://instagram.com/p/Aother9/')['reason'] == 'receipt_binding_conflict'
    assert command('receipt ' + old['receipt_id'])['status'] == 'blocked'
    lookup = 'receipt ' + r['receipt_id']
    catalog = tmp_path / 'plugin-data' / 'media-scout' / 'data.db'
    before_receipt = catalog.read_bytes()
    outcome = importlib.import_module(f'{plugin.__name__}.outcome')
    connect = outcome._connect
    from contextlib import contextmanager
    with monkeypatch.context() as patch:
        def forbid_open():
            raise AssertionError('receipt must not open a writable database')
        patch.setattr(plugin, '_db', forbid_open)
        assert command(lookup) == dict(status='found', receipt_id=r['receipt_id'], media_id=r['media_id'],
                                       source_url=url, origin_message_id='555', delivery='native_command_reply_unverified')
        live['KEY'] = 'other'
        assert command(lookup) == dict(status='blocked', reason='receipt_not_available_in_this_dm')
        live['KEY'] = 'agent:main:telegram:dm:222'
        settings['telegram_bot_id'] = '444'
        receiver._bot.id = 444
        assert command(lookup) == dict(status='blocked', reason='receipt_not_available_in_this_dm')
        settings['telegram_bot_id'] = '333'
        receiver._bot.id = 333

        @contextmanager
        def revoke_during_query(path, mode):
            with connect(path, mode) as db:
                db.set_trace_callback(lambda sql: live.update(ACTOR_ID='999') if 'SELECT r.media_id' in sql else None)
                yield db
        patch.setattr(outcome, '_connect', revoke_during_query)
        assert command(lookup) == dict(status='blocked', reason='receipt_not_available_in_this_dm')
        live['ACTOR_ID'] = '222'
    assert catalog.read_bytes() == before_receipt
    assert command(lookup, {'platform': 'telegram'})['status'] == 'blocked'  # no typed ingress
    live['ACTOR_ID'] = '111'
    assert command(lookup)['status'] == 'blocked'
    live['ACTOR_ID'] = '222'
    settings['telegram_bot_id'] = '444'
    receiver._bot.id = 444
    assert command(lookup)['reason'] == 'receipt_not_available_in_this_dm'
    live['USER_ID'] = '111'  # numeric equality with the Discord owner grants no catalog access
    ctx = SimpleNamespace(get_config=settings.get)
    assert json.loads(plugin._handler(ctx, {'action': 'status'})) == {
        'status': 'blocked', 'reason': 'use_bound_telegram_intake_command'}
    with closing(plugin._db()) as db:
        assert db.execute('SELECT message_id,platform FROM receipts ORDER BY rowid').fetchall() == [
            ('555', 'discord'), ('tg1:333:222:555', 'telegram')]


def test_bound_public_mp4_timeline_has_exact_readback(monkeypatch, tmp_path):
    import shutil
    import subprocess

    import pytest

    if any(shutil.which(p) is None for p in ('bwrap', 'ffmpeg', 'ffprobe')):
        pytest.skip('requires local Bubblewrap and FFmpeg')
    plugin, command, settings, live, _ = telegram_fixture(monkeypatch, tmp_path)
    clip = tmp_path / 'timeline.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=96x64:r=5',
                    '-t', '1', '-c:v', 'mpeg4', str(clip)], check=True, timeout=10)
    settings.update(allow_local_extraction=True, allow_public_video=True)
    public = importlib.import_module(f'{plugin.__name__}.public_video')
    preview = importlib.import_module(f'{plugin.__name__}.local_preview')
    url = 'https://example.org/fixture.mp4'
    sent = []

    def fetch(source):
        assert source == url
        sent.append(source)
        return clip.read_bytes()

    monkeypatch.setattr(public, 'fetch', fetch)
    receipt = command('submit ' + url)['receipt_id']
    extract = f'extract {receipt} timeline'
    assert command(extract + ' extra')['status'] == 'blocked' and sent == []
    output = command(extract)
    assert output['status'] == 'partial', output
    assert [v['seek_seconds'] for v in output['coverage']['video_samples']] == [0, 0.5, 0.8]
    assert 'artifact' not in output and sent == [url]
    result = f"result {receipt} {output['extraction_sha256']}"
    dbfile = plugin._data_root() / 'data.db'
    saved = dbfile.read_bytes()

    def unexpected(*args, **kwargs):
        raise AssertionError('readback did new extraction work')

    monkeypatch.setattr(preview, '_produce', unexpected)
    monkeypatch.setattr(public, 'fetch', unexpected)
    exact = command(result)
    assert exact == dict(status='partial', receipt_id=receipt, extraction_sha256=output['extraction_sha256'],
                         method='local_sandboxed_ffmpeg', delivery='native_command_reply_unverified'), exact
    assert command(extract) == {**output, 'reused': True}
    live['KEY'] = 'other-session'
    assert command(result)['reason'] == 'receipt_not_available_in_this_dm'
    live['KEY'] = 'agent:main:telegram:dm:222'
    settings['allow_public_video'] = False
    assert command(result)['reason'] == 'public_acquisition_disabled'
    assert dbfile.read_bytes() == saved


def test_bound_article_excerpt_reads_exact_partial_evidence_without_fetch_or_effect(monkeypatch, tmp_path):
    plugin, command, settings, live, receiver = telegram_fixture(monkeypatch, tmp_path)
    url = 'https://example.org/sample.html'
    settings.update(allow_local_extraction=True, allow_public_articles=True)
    dbfile = plugin._data_root() / 'data.db'
    assert command(f"excerpt {'0' * 32} {'0' * 64}")['reason'] == 'receipt_not_available_in_this_dm'
    assert not dbfile.exists()
    receipt = command('submit ' + url)['receipt_id']
    transport = importlib.import_module(f'{plugin.__name__}.public_video')
    fetches = []

    def fetch(target, **kwargs):
        assert target == url and kwargs['media_types'] == {b'text/html'}
        fetches.append(target)
        return (b'<article><p>Measure the water at dawn. A visible note includes https://example.net and '
                b'@somebody and /publish and example.com.</p><p>' + b'Water level. ' * 100 + b'</p></article>')

    monkeypatch.setattr(transport, 'request', fetch)
    result = command(f'extract {receipt}')
    digest = result['extraction_sha256']
    query = f'excerpt {receipt} {digest}'
    before = dbfile.read_bytes()
    report = command(query)
    assert report.get('status') == 'partial', report
    assert report['receipt_id'] == receipt and report['extraction_sha256'] == digest
    assert report['method'] == 'static_html_text' and report['trust'] == 'unverified_source_text'
    assert report['display_modified'] is True and report['truncated'] is True
    assert 'Measure the water at dawn' in report['excerpt'] and len(report['excerpt']) <= 720
    assert not any(t in report['excerpt'] for t in ('https://', '@', '/', 'example.com', '\n'))
    assert set(report) == {'status', 'receipt_id', 'extraction_sha256', 'method', 'trust', 'excerpt',
                           'truncated', 'display_modified', 'delivery'}
    assert report['delivery'] == 'native_command_reply_unverified'
    assert command(query) == report
    live['KEY'] = 'other-session'
    assert command(query)['reason'] == 'receipt_not_available_in_this_dm'
    live['KEY'] = 'agent:main:telegram:dm:222'
    assert command(f"excerpt {receipt} {'0' * 64}")['reason'] == 'extraction_bundle_unavailable'
    settings['allow_public_articles'] = False
    assert command(query)['reason'] == 'public_acquisition_disabled'
    settings['allow_public_articles'] = True
    assert command(query) == report
    assert fetches == [url] and dbfile.read_bytes() == before


def test_owner_proposal_exact_readback(monkeypatch, tmp_path):
    plugin, command, settings, live, receiver = telegram_fixture(monkeypatch, tmp_path)
    settings.update(allow_local_extraction=True, allow_public_articles=True, behavior_policy={'version': 1})
    transport = importlib.import_module(f'{plugin.__name__}.public_video')
    monkeypatch.setattr(transport, 'request', lambda *a, **k: b'<article><p>Offline synthetic article.</p></article>')
    receipt = command('submit https://example.org/test.html')['receipt_id']
    digest = command(f'extract {receipt}')['extraction_sha256']
    def forbidden(*args, **kwargs):
        raise AssertionError('proposal or outcome attempted extraction')
    monkeypatch.setattr(transport, 'request', forbidden)
    proposal = command(f'propose {receipt} {digest} reference')
    assert proposal['status'] == 'recorded', proposal
    assert proposal['assessment_origin'] == 'telegram_owner_selection_v1'
    assert proposal['candidate'] == 'reference' and proposal['executed'] is False
    decision = proposal['decision_id']
    assert command(f'outcome {receipt} {decision}') == proposal
    assert command(f'propose {receipt} {digest} reference') == proposal
    with closing(plugin._db()) as db:
        db.executemany('INSERT INTO scout_decisions VALUES(?,?,?)',
                       [(f'{n:064x}', receipt, '{}') for n in range(31)])
        db.commit()
    assert command(f'propose {receipt} {digest} defer')['reason'] == 'receipt_decision_limit'
    assert command(f'propose {receipt} {digest} reference') == proposal


def test_proposal_revocations_and_atomic_rollback(monkeypatch, tmp_path):
    plugin, command, settings, live, receiver = telegram_fixture(monkeypatch, tmp_path)
    settings.update(allow_local_extraction=True, allow_public_articles=True, behavior_policy={'version': 1})
    assert command(f"propose {'0'*32} {'0'*64} defer")['status'] == 'blocked'
    assert not (tmp_path / 'plugin-data/media-scout/data.db').exists()
    transport = importlib.import_module(f'{plugin.__name__}.public_video')
    preview = importlib.import_module(f'{plugin.__name__}.local_preview')
    monkeypatch.setattr(transport, 'request', lambda *a, **k: b'<article><p>Offline article.</p></article>')
    receipt = command('submit https://example.org/test.html')['receipt_id']
    digest = command(f'extract {receipt}')['extraction_sha256']
    request = f'propose {receipt} {digest} defer'
    outcome = importlib.import_module(f'{plugin.__name__}.outcome')
    from contextlib import contextmanager
    connect = outcome._connect
    @contextmanager
    def revoke_on_insert(path, mode):
        with connect(path, mode) as db:
            db.set_trace_callback(lambda sql: settings.update(behavior_policy={'version': 1, 'intake_adapters': ['discord']})
                                  if sql.startswith('INSERT INTO scout_decisions') else None)
            yield db
    monkeypatch.setattr(outcome, '_connect', revoke_on_insert)
    assert command(request)['status'] == 'blocked'
    assert settings['behavior_policy']['intake_adapters'] == ['discord']
    monkeypatch.setattr(outcome, '_connect', connect)
    settings['behavior_policy'] = {'version': 1}
    with closing(plugin._db()) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='scout_decisions'").fetchone()
    original = preview.verified_link
    calls = []
    def revoke(*a, **k):
        result = original(*a, **k)
        calls.append(1)
        if len(calls) == 2:
            settings['allow_public_articles'] = False
        return result
    monkeypatch.setattr(preview, 'verified_link', revoke)
    assert command(request)['status'] == 'blocked'
    with closing(plugin._db()) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='scout_decisions'").fetchone()
    settings['allow_public_articles'] = True
    monkeypatch.setattr(preview, 'verified_link', original)
    proposal = command(request)
    assert proposal['status'] == 'recorded'
    read = f"outcome {receipt} {proposal['decision_id']}"
    assert command(request) == proposal and command(read) == proposal
    with closing(plugin._db()) as db:
        assert db.execute('SELECT count(*) FROM scout_decisions').fetchone()[0] == 1
    settings['telegram_bot_id'] = '444'
    receiver._bot.id = 444
    assert command(read)['status'] == 'blocked'
    settings['telegram_bot_id'] = '333'
    receiver._bot.id = 333
    live['KEY'] = 'different'
    assert command(read)['status'] == 'blocked'
    live['KEY'] = 'agent:main:telegram:dm:222'
    settings['behavior_policy'] = {'version': 1, 'intake_adapters': ['discord']}
    assert command(read)['status'] == 'blocked'
    settings['behavior_policy'] = {'version': 1}
    settings['allow_public_articles'] = False
    assert command(read)['status'] == 'blocked'
    settings['allow_public_articles'] = True
    with closing(plugin._db()) as db:
        cache = db.execute('SELECT path FROM cache_files WHERE sha256=?', (digest,)).fetchone()[0]
    (plugin._data_root() / cache).unlink()
    assert command(read)['status'] == 'blocked'


def test_proposal_opt_out_and_corrupt_replay_fail_closed(monkeypatch, tmp_path):
    plugin, command, settings, *_ = telegram_fixture(monkeypatch, tmp_path)
    settings.update(allow_local_extraction=True, allow_public_articles=True, behavior_policy={'version': 1})
    transport = importlib.import_module(f'{plugin.__name__}.public_video')
    monkeypatch.setattr(transport, 'request', lambda *a, **k: b'<article><p>Offline article.</p></article>')
    receipt = command('submit https://example.org/test.html')['receipt_id']
    digest = command(f'extract {receipt}')['extraction_sha256']
    request = f'propose {receipt} {digest} reference'
    with closing(plugin._db()) as db:
        db.execute("UPDATE receipts SET source_text='keep this private' WHERE receipt_id=?", (receipt,))
        db.commit()
    assert command(request)['status'] == 'blocked'
    with closing(plugin._db()) as db:
        db.execute("UPDATE receipts SET source_text='https://example.org/test.html' WHERE receipt_id=?", (receipt,))
        db.commit()
    proposal = command(request)
    assert proposal['status'] == 'recorded'
    read = f"outcome {receipt} {proposal['decision_id']}"
    with closing(plugin._db()) as db:
        db.execute("UPDATE scout_decisions SET result=? WHERE id=?", ('{"unexpected":"secret"}', proposal['decision_id']))
        db.commit()
    assert command(request)['status'] == 'blocked'
    assert command(read)['status'] == 'blocked'
    assert 'secret' not in str(command(read))


def test_pdf_excerpt_keeps_page_identity_and_does_not_decode_again(monkeypatch, tmp_path):
    plugin, command, settings, *_ = telegram_fixture(monkeypatch, tmp_path)
    url = 'https://example.org/guide.pdf'
    settings.update(allow_local_extraction=True, allow_public_pdf=True)
    transport = importlib.import_module(f'{plugin.__name__}.public_video')
    pdf = importlib.import_module(f'{plugin.__name__}.public_pdf')
    calls = []

    def fetch(target, **kwargs):
        assert target == url and kwargs['media_types'] == {b'application/pdf'}
        calls.append('fetch')
        return b'%PDF-1.7\nfixture only'

    def decode(argv, *_):
        assert argv[0] == '/usr/bin/pdftotext'
        calls.append('decode')
        return b'First page https://example.net @everyone\f\fThird page\f'

    monkeypatch.setattr(transport, 'request', fetch)
    monkeypatch.setattr(pdf, 'available', lambda: True)
    monkeypatch.setattr(pdf.local_preview, '_run_isolated', decode)
    receipt = command(f'submit {url}')['receipt_id']
    bundle = command(f'extract {receipt}')
    digest = bundle['extraction_sha256']
    dbfile = plugin._data_root() / 'data.db'
    before = dbfile.read_bytes()
    identity = f'excerpt {receipt} {digest}'
    first = command(identity + ' 1')
    assert first == dict(status='partial', receipt_id=receipt, extraction_sha256=digest,
                         method='poppler_text_layer', page=1, trust='unverified_source_text',
                         excerpt='First page everyone', display_modified=True, truncated=False,
                         delivery='native_command_reply_unverified'), first
    assert command(identity + ' 2')['reason'] == 'no_readable_text_on_sampled_page'
    assert command(identity + ' 3')['excerpt'] == 'Third page'
    assert command(identity)['reason'] == 'pdf_excerpt_requires_page'
    for page in ('0', '4', '01', '-1', '１', '1 2'):
        assert command(identity + ' ' + page)['status'] == 'blocked'
    settings['allow_public_pdf'] = False
    assert command(identity + ' 1')['reason'] == 'public_acquisition_disabled'
    assert calls == ['fetch', 'decode'] and dbfile.read_bytes() == before
