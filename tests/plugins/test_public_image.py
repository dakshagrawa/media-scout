"""Public image lane: the pinned transport and offline decoder are separate boundaries."""
from contextlib import closing
import hashlib
import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile

import pytest

from test_media_scout_core import load_module


@pytest.mark.parametrize('suffix,content_type,magic', [
    ('png', b'image/png', b'\x89PNG\r\n\x1a\n'), ('jpeg', b'image/jpeg', b'\xff\xd8\xff')])
def test_public_image_is_receipt_bound_and_offline(monkeypatch, tmp_path, suffix, content_type, magic):
    plugin = load_module(monkeypatch, tmp_path)
    source = dict(platform='discord', user_id='owner', guild_id='7', parent_chat_id='8',
                  chat_id='42', thread_id='42', session_key='key')
    env = dict(PLATFORM='discord', USER_ID='owner', ACTOR_ID='owner', SCOPE_ID='7', PARENT_CHAT_ID='8',
               CHAT_ID='42', THREAD_ID='42', KEY='key')
    get = lambda key: env.get(key.removeprefix('HERMES_SESSION_'), '')
    monkeypatch.setitem(sys.modules, 'gateway.session_context', SimpleNamespace(
        bound_session_env=get, get_session_env=lambda key, default='': get(key) or default))
    settings: dict[str, object] = dict(owner_id='owner', guild_id='7', parent_channel_id='8', allow_local_extraction=True,
                    allow_public_video=True, allow_public_articles=True)
    ctx = SimpleNamespace(get_config=settings.get)
    url = f'https://example.org/sample.{suffix}'
    with closing(plugin._db()) as db:
        receipt = plugin.capture_receipt(db, 'image-fixture', source, url)
    transport = importlib.import_module(f'{plugin.__name__}.public_video')
    preview = importlib.import_module(f'{plugin.__name__}.local_preview')
    fetched = []
    decoded = []
    data = magic + b'synthetic source bytes'
    png = b'\x89PNG\r\n\x1a\n' + b'preview fixture'
    phase = 'malformed'

    def request(target, **options):
        assert target == url and options['media_types'] == {content_type}
        assert options['limit'] <= 8 * 1024 * 1024
        assert options['error_scope'] == 'image'
        fetched.append(target)
        if phase == 'malformed':
            return b'\xff\xd8\xff' if suffix == 'png' else b'\x89PNG\r\n\x1a\n'
        if phase == 'revoke':
            settings['behavior_policy'] = dict(version=1, public_source_lanes=[])
        return data

    def decode(command, input_file, deadline, limit):
        input_file.seek(0)
        assert input_file.read() == data and command[0] == '/usr/bin/ffmpeg'
        assert command[command.index('-protocol_whitelist') + 1] == 'pipe'
        assert limit <= 768 * 1024
        decoded.append(True)
        return png

    monkeypatch.setattr(transport, 'request', request)
    monkeypatch.setattr(preview, '_run_isolated', decode)

    def extract(**options):
        return json.loads(plugin._handler(ctx, dict(action='extract', receipt_id=receipt['receipt_id'], **options)))

    assert extract()['reason'] == 'public_acquisition_disabled' and not fetched
    settings['allow_public_image'] = True
    assert extract(include_transcript=True)['reason'] == 'image_audio_not_applicable' and not fetched
    assert extract(artifact_sha256='0' * 64)['reason'] == 'choose_one_extraction_input' and not fetched
    env['ACTOR_ID'] = 'different-sender'
    assert extract()['status'] == 'blocked' and not fetched
    env['ACTOR_ID'] = 'owner'
    env['THREAD_ID'] = 'wrong'
    assert extract()['status'] == 'blocked' and not fetched
    env['THREAD_ID'] = '42'
    assert extract()['reason'] == 'invalid_public_image_header' and not decoded
    phase = 'revoke'
    assert extract()['reason'] == 'public_acquisition_disabled' and not decoded
    with closing(plugin._db()) as db:
        assert db.execute('SELECT COUNT(*) FROM cache_files').fetchone() == (0,)
    fetched.clear()
    phase = 'success'
    settings['behavior_policy'] = dict(version=1, public_source_lanes=['image'])
    sample = extract()
    assert sample['status'] == 'partial' and sample['source_url'] == url, sample
    assert sample['acquisition'] == 'public_still_image_https'
    assert sample['input_sha256'] == hashlib.sha256(data).hexdigest()
    assert sample['vision'] == 'not_run' and sample['transcription'] == 'not_applicable'
    assert sample['coverage']['slides'] == [dict(index=1, status='decoded', artifact='slide-001.png')]
    bundle_path = Path(plugin._data_root()) / sample['artifact']
    with zipfile.ZipFile(bundle_path) as bundle:
        assert set(bundle.namelist()) == {'packet.json', 'slide-001.png'}
        assert bundle.read('slide-001.png') == png
    assert extract() == {**sample, 'reused': True}
    assert fetched == [url] and decoded == [True]
    settings['behavior_policy'] = dict(version=1, public_source_lanes=['article'])
    assert extract()['reason'] == 'public_acquisition_disabled' and fetched == [url]
    settings['behavior_policy'] = dict(version=1, public_source_lanes=['image'])
    assert extract() == {**sample, 'reused': True} and fetched == [url]
    settings['allow_public_image'] = False
    assert extract()['reason'] == 'public_acquisition_disabled' and fetched == [url]
    assert all(path.name in {'.preview.lock', bundle_path.name} for path in bundle_path.parent.iterdir())


def test_public_image_identity_does_not_widen_web_admission(monkeypatch, tmp_path):
    plugin = load_module(monkeypatch, tmp_path)
    image = importlib.import_module(f'{plugin.__name__}.public_image')
    canonical = 'https://example.org/Photos/ExactCase.JPEG'
    assert image.identity(canonical).canonical_url == canonical
    for url in (
        'https://example.org/sample.png?view=thumb', 'https://example.org/sample.jpg?',
        'https://example.org/sample.png#', 'https://example.org/sample.png#foo',
        'https://example.org/sample.svg', 'https://example.org/sample.webp', 'https://example.org/sample.png/',
        'https://example.org/%2e/sample.jpg', 'https://example.org/../sample.png',
        'https://instagram.com/sample.png', 'https://example.org:443/sample.png',
        'http://example.org/sample.png', 'https://local.test/sample.png', 'https://127.0.0.1/sample.png',
    ):
        assert image.identity(url) is None, url
