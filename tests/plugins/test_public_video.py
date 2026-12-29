"""Source-bound acquisition and preview regression, without external requests."""
import asyncio
from contextlib import closing
import importlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import types
import zipfile

import pytest
from test_media_scout_core import load_module


def test_extract_public_video_caches_receipt_bound_preview(monkeypatch, tmp_path):
    if any(shutil.which(p) is None for p in ('bwrap', 'ffmpeg', 'ffprobe')):
        pytest.skip('requires local Bubblewrap and FFmpeg')
    fixture = tmp_path / 'fixture.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=96x64:r=5',
                    '-t', '1', '-c:v', 'mpeg4', str(fixture)], check=True, timeout=10)
    plugin = load_module(monkeypatch, tmp_path)
    source = dict(platform='discord', user_id='owner', guild_id='7', parent_chat_id='8',
                  chat_id='42', thread_id='42', session_key='key')
    env = dict(PLATFORM='discord', USER_ID='owner', ACTOR_ID='owner', SCOPE_ID='7', PARENT_CHAT_ID='8',
               CHAT_ID='42', THREAD_ID='42', KEY='key')
    gateway = types.ModuleType('gateway.session_context')
    lookup = lambda name: env.get(name.removeprefix('HERMES_SESSION_'), '')
    setattr(gateway, 'bound_session_env', lookup)
    setattr(gateway, 'get_session_env', lambda name, default='': lookup(name) or default)
    monkeypatch.setitem(sys.modules, 'gateway.session_context', gateway)
    options = dict(owner_id='owner', guild_id='7', parent_channel_id='8',
                   allow_local_extraction=True, allow_public_video=True)
    tools = {}
    ctx = types.SimpleNamespace(get_config=options.get, register_tool=lambda **kw: tools.update({kw['name']: kw}),
          register_command=lambda *a, **k: None, register_skill=lambda *a: None, register_hook=lambda *a: None)
    plugin.register(ctx)
    url = 'https://public.example.com/media/fixture.mp4'
    with closing(plugin._db()) as db:
        receipt = plugin.capture_receipt(db, 'message', source, url)

    def extract():
        return json.loads(asyncio.run(tools['media_scout']['handler'](
            {'action': 'extract', 'receipt_id': receipt['receipt_id']})))

    assert 'extract' in tools['media_scout']['schema']['parameters']['properties']['action']['enum']
    public = importlib.import_module(f'{plugin.__name__}.public_video')
    fetches = []

    def fetch(received):
        assert received == url
        fetches.append(received)
        return fixture.read_bytes()

    monkeypatch.setattr(public, 'fetch', fetch)
    env['THREAD_ID'] = 'wrong'
    assert extract()['status'] == 'blocked' and not fetches
    env['THREAD_ID'] = '42'
    result = extract()
    assert result['status'] == 'partial' and result['source_url'] == url and result['source_verified'] is True, result
    assert result['acquisition'] == 'direct_public_https' and not result['reused']
    with zipfile.ZipFile(plugin._data_root() / result['artifact']) as bundle:
        packet = json.loads(bundle.read('packet.json'))
        assert packet['source_url'] == url and packet['source_verified'] is True
        assert packet['receipt_id'] == receipt['receipt_id'] and 'frame.png' in bundle.namelist()
    assert extract()['reused'] is True and fetches == [url]
    stt = importlib.import_module(f'{plugin.__name__}.local_stt')
    preview = importlib.import_module(f'{plugin.__name__}.local_preview')

    def should_not_run(*args, **kwargs):
        raise AssertionError('cached silent video cannot fetch, decode, or transcribe')

    options['local_stt_model_dir'] = '/fixture'
    with monkeypatch.context() as offline:
        offline.setattr(stt, 'backend', lambda _: {'revision': 'a' * 64})
        offline.setattr(stt, 'transcribe', should_not_run)
        offline.setattr(public, 'fetch', should_not_run)
        offline.setattr(preview, '_produce', should_not_run)
        command = {'action': 'extract', 'receipt_id': receipt['receipt_id'], 'include_transcript': True}
        enriched = json.loads(asyncio.run(tools['media_scout']['handler'](command)))
        assert enriched['status'] == 'partial' and enriched['transcription'] == 'audio_unavailable', enriched
        assert enriched['transcript_input_reused'] is False and 'transcript' not in enriched
        assert enriched['input_sha256'] == result['input_sha256'] and enriched['fetched_at'] == result['fetched_at']
        assert json.loads(asyncio.run(tools['media_scout']['handler'](command))) == {**enriched, 'reused': True}
    with closing(plugin._db()) as db:
        claim = plugin.claim(db, receipt['media_id'], 'owner')
    forged_path = result['artifact'].replace('/public-', '/./public-')
    forged = json.loads(plugin._handler(ctx, dict(action='register_cache', path=forged_path,
                        media_id=receipt['media_id'], claim_token=claim['claim_token'])))
    assert forged == {'error': 'public extraction cache is reserved'}
    timeline_args = dict(action='extract', receipt_id=receipt['receipt_id'], sample_timeline=True)
    timeline = json.loads(asyncio.run(tools['media_scout']['handler'](timeline_args)))
    assert timeline['status'] == 'partial' and timeline['artifact'] != result['artifact'], timeline
    assert [sample['seek_seconds'] for sample in timeline['coverage']['video_samples']] == [0, 0.5, 0.8]
    assert timeline['coverage']['video_sample_time_basis'] == 'requested_seek_not_frame_pts'
    assert timeline['source_verified'] is True and timeline['vision'] == 'not_run'
    assert json.loads(asyncio.run(tools['media_scout']['handler'](timeline_args))) == {**timeline, 'reused': True}
    assert json.loads(asyncio.run(tools['media_scout']['handler'](dict(timeline_args, sample_timeline=1))))['reason'] == 'invalid_sample_timeline'
    assert json.loads(asyncio.run(tools['media_scout']['handler'](dict(timeline_args, action='extract_cached'))))['reason'] == 'timeline_requires_direct_public_mp4'
    env['ACTOR_ID'] = 'other'
    assert json.loads(asyncio.run(tools['media_scout']['handler'](timeline_args)))['reason'] == 'trusted_origin_required'
    env['ACTOR_ID'] = 'owner'
    assert fetches == [url, url]
    options['allow_public_video'] = False
    assert extract()['status'] == 'blocked' and fetches == [url, url]
    assert not list(Path(plugin._data_root()).rglob('*.mp4'))

    for color in ('red', 'blue'):
        image = plugin._data_root() / 'cache' / receipt['media_id'] / f'{color}.png'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'color=c={color}:s=96x64',
                        '-frames:v', '1', '-threads', '1', str(image)], check=True, timeout=10)
    hashes = []
    for color in ('red', 'blue'):
        registered = json.loads(plugin._handler(ctx, dict(action='register_cache',
                          path=f"cache/{receipt['media_id']}/{color}.png", media_id=receipt['media_id'],
                          claim_token=claim['claim_token'])))
        hashes.append(registered['sha256'])
    def images(slides, **kwargs):
        return json.loads(asyncio.run(tools['media_scout']['handler'](
            dict(action='extract_cached', receipt_id=receipt['receipt_id'], slide_sha256s=slides, **kwargs))))
    slides = [hashes[0], None, hashes[1]]
    ordered = images(slides)
    assert ordered['status'] == 'partial' and ordered['source_verified'] is False, ordered
    assert ordered['coverage']['order'] == 'caller_supplied_not_verified'
    assert [r['status'] for r in ordered['coverage']['slides']] == ['decoded', 'missing', 'decoded']
    assert images(slides)['reused'] is True
    assert images(list(reversed(slides)))['artifact'] != ordered['artifact']
    assert images([hashes[0], '0' * 64, None])['status'] == 'blocked'
    with zipfile.ZipFile(plugin._data_root() / ordered['artifact']) as bundle:
        assert set(bundle.namelist()) == {'packet.json', 'slide-001.png', 'slide-003.png'}
    assert images(slides, include_ocr=True)['reason'] == 'local_ocr_disabled'
    options['allow_local_ocr'] = True
    ocr = importlib.import_module(f'{plugin.__name__}.local_ocr')
    monkeypatch.setattr(ocr, '_available', lambda: False)
    unavailable = images(slides, include_ocr=True)
    assert unavailable['artifact'] == ordered['artifact'] and unavailable['ocr'] == 'unavailable'
    monkeypatch.setattr(ocr, 'revision', lambda: 'a' * 24)
    calls = []
    def recognize(image):
        calls.append(image)
        return dict(status='text_available', text='Synthetic labels')
    monkeypatch.setattr(ocr, 'recognize', recognize)
    read = images(slides, include_ocr=True)
    assert read['status'] == 'partial' and read['vision'] == 'not_run'
    assert read['artifact'] != ordered['artifact']
    assert [(item['artifact'], item['text']) for item in read['ocr_result']['samples']] == [
        ('slide-001.png', 'Synthetic labels'), ('slide-003.png', 'Synthetic labels')]
    with zipfile.ZipFile(plugin._data_root() / read['artifact']) as bundle:
        assert json.loads(bundle.read('ocr.json')) == read['ocr_result']
    assert images(slides, include_ocr=True)['ocr_result'] == read['ocr_result'] and len(calls) == 2
    monkeypatch.setattr(ocr, 'revision', lambda: 'b' * 24)
    assert images(slides, include_ocr=True)['artifact'] != read['artifact'] and len(calls) == 4
    options['allow_local_ocr'] = False
    assert images(slides, include_ocr=True)['reason'] == 'local_ocr_disabled'
    env['THREAD_ID'] = 'wrong'
    assert images(slides)['status'] == 'blocked'


def test_public_transport_rechecks_admission_and_binds_the_socket(monkeypatch, tmp_path):
    plugin = load_module(monkeypatch, tmp_path)
    module = importlib.import_module(f'{plugin.__name__}.public_video')
    seen = []
    url = 'https://public.example.com/media/sample.mp4'

    def run(command, stdin, deadline, cap, **kwargs):
        seen.append(command)
        if '/usr/bin/getent' == command[0]:
            return b'93.184.215.14 STREAM public.example.com\n'
        return b'fixture bytes\n200\nvideo/mp4'

    monkeypatch.setattr(module, 'run_bounded', run)
    assert module.fetch(url) == b'fixture bytes'
    cmd = seen[1]
    assert cmd[:2] == ['/usr/bin/curl', '-q'] and '--location' not in cmd
    assert cmd[cmd.index('--resolve') + 1] == 'public.example.com:443:93.184.215.14'
    assert cmd[cmd.index('--noproxy') + 1] == '*' and cmd[-1] == url
    for rejected in ('https://127.0.0.1/a.mp4', 'https://public.example.com:8443/a.mp4',
                     'https://public.example.com/a.mp4?token=private', 'https://public.example.com/a.m3u8'):
        with pytest.raises(ValueError):
            module.fetch(rejected)
    assert len(seen) == 2

    def private_dns(command, *args, **kwargs):
        assert command[0] == '/usr/bin/getent'
        return b'93.184.215.14 STREAM public.example.com\n192.168.2.5 STREAM public.example.com\n'

    monkeypatch.setattr(module, 'run_bounded', private_dns)
    with pytest.raises(ValueError, match='non_public_video_address'):
        module.fetch(url)

    def redirect(command, *args, **kwargs):
        if command[0] == '/usr/bin/getent':
            return b'93.184.215.14 STREAM public.example.com\n'
        return b'' + b'\n302\ntext/html'

    monkeypatch.setattr(module, 'run_bounded', redirect)
    with pytest.raises(ValueError, match='video_redirect_not_followed'):
        module.fetch(url)
