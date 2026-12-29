from contextlib import closing
import asyncio
import importlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import types

import pytest

from test_public_video import load_module

URL = 'https://mastodon.social/@fixture/105800770571984719'
CDN = 'https://files.mastodon.social/media_attachments/files/001/002/003/original/aabbcc.mp4'
STATUS = {'id': '105800770571984719', 'url': URL, 'visibility': 'public',
          'account': {'acct': 'fixture'}, 'content': '<p>Demo<br>second line</p>',
          'media_attachments': [{'id': '1002003', 'type': 'video', 'url': CDN}]}


def test_receipt_to_public_social_evidence(monkeypatch, tmp_path):
    if any(shutil.which(p) is None for p in ('bwrap', 'ffmpeg', 'ffprobe')):
        pytest.skip('requires local Bubblewrap and FFmpeg')
    plugin = load_module(monkeypatch, tmp_path)
    env = dict(PLATFORM='discord', USER_ID='owner', SCOPE_ID='7', PARENT_CHAT_ID='8',
               CHAT_ID='42', THREAD_ID='42', KEY='key')
    lookup = lambda name: env.get(name.removeprefix('HERMES_SESSION_'), '')
    monkeypatch.setitem(sys.modules, 'gateway.session_context', types.SimpleNamespace(
        bound_session_env=lookup, get_session_env=lambda name, default='': lookup(name) or default))
    settings = dict(owner_id='owner', guild_id='7', parent_channel_id='8',
                    allow_local_extraction=True, allow_mastodon_social=True,
                    behavior_policy={'version': 1, 'review_mode': 'candidate'})
    tools = {}
    ctx = types.SimpleNamespace(get_config=settings.get,
          register_tool=lambda **kw: tools.update({kw['name']: kw}),
          register_command=lambda *a, **k: None, register_skill=lambda *a: None, register_hook=lambda *a: None)
    plugin.register(ctx)
    with closing(plugin._db()) as db:
        receipt = plugin.capture_receipt(db, 'social-message', dict(platform='discord', user_id='owner',
                 guild_id='7', parent_chat_id='8', chat_id='42', thread_id='42', session_key='key'), URL)
    assert plugin.parse_source_url(URL) is not None, 'missing native social identity'
    video = importlib.import_module(f'{plugin.__name__}.public_video')
    seen = []
    data = subprocess.run([shutil.which('ffmpeg'), '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=96x64',
                           '-t', '1', '-c:v', 'mpeg4', '-movflags', 'frag_keyframe+empty_moov',
                           '-f', 'mp4', 'pipe:1'], check=True, capture_output=True, timeout=10).stdout

    def request(url, **kwargs):
        seen.append(url)
        if url == 'https://mastodon.social/api/v1/statuses/105800770571984719':
            return json.dumps(STATUS).encode()
        assert url == CDN
        return data

    monkeypatch.setattr(video, 'request', request)

    def call(action, **args):
        return json.loads(asyncio.run(tools['media_scout']['handler'](dict(action=action, **args))))

    def extract():
        return call('extract', receipt_id=receipt['receipt_id'])

    settings['allow_mastodon_social'] = False
    assert extract()['status'] == 'blocked' and seen == []
    settings['allow_mastodon_social'] = True
    result = extract()
    assert result['status'] == 'partial', result
    assert result['acquisition'] == 'mastodon_social_status_api' and result['source_url'] == URL
    assert result['source_author'] == 'fixture' and result['creator_caption'] == 'Demo second line'
    assert result['coverage']['frame'] == 'sampled_only'
    samples = result['coverage']['video_samples']
    assert [s['artifact'] for s in samples] == ['frame.png', 'frame-middle.png', 'frame-later.png']
    assert 0 < samples[1]['seek_seconds'] < samples[2]['seek_seconds'] < result['coverage']['duration_seconds']
    assert extract()['reused'] and len(seen) == 2
    assert call('extract', receipt_id=receipt['receipt_id'], include_ocr=True).get('reason') == 'local_ocr_disabled'
    settings['allow_local_ocr'] = True
    ocr = importlib.import_module(f'{plugin.__name__}.local_ocr')
    monkeypatch.setattr(ocr, 'revision', lambda: '1' * 24)
    reads = []

    def recognize(png):
        assert png.startswith(b'\x89PNG\r\n\x1a\n')
        reads.append(True)
        return {'status': 'text_available', 'text': 'Visible fixture text'}

    monkeypatch.setattr(ocr, 'recognize', recognize)
    requested = dict(receipt_id=receipt['receipt_id'], include_ocr=True)
    recognized = call('extract', **requested)
    assert recognized['ocr'] == 'sample_text_available' and recognized['vision'] == 'not_run'
    assert recognized['ocr_result']['unverified_text'] is True
    assert [x['text'] for x in recognized['ocr_result']['samples']] == ['Visible fixture text'] * 3
    assert len(seen) == 2, 'OCR enrichment must reuse the verified existing media bundle'
    assert call('extract', **requested)['reused'] and len(reads) == 3
    assert recognized['extraction_sha256'] != result['extraction_sha256']
    result = recognized
    claim = call('claim', media_id=receipt['media_id'])
    save = dict(**receipt, claim_token=claim['claim_token'], summary='A short demonstration with a frame.',
                extraction_sha256=result.get('extraction_sha256', '0'*64),
                evidence={'audio': 0, 'visual': 1, 'pictures': 0, 'times': [], 'visual_mode': 'full',
                          'audio_unavailable_reason': 'no_audio_track',
                          'observations': 'The sampled fixture is a blue video frame.',
                          'limitations': 'One frame; no complete visual coverage.'})
    assert call('save', **save, coverage='complete').get('error') == 'extraction-linked evidence cannot be complete'
    assert call('save', **dict(save, extraction_sha256='0'*64), coverage='partial').get('error') == 'extraction bundle unavailable'
    env['THREAD_ID'] = 'wrong'
    assert call('save', **save, coverage='partial').get('error') == 'extraction receipt origin not authorized'
    env['THREAD_ID'] = '42'
    saved = call('save', **save, coverage='partial')
    item = call('get', media_id=receipt['media_id'])
    assert saved['evidence_hash'] == item['evidence_hash']
    assert result['extraction_sha256'] in Path(item['evidence_path']).read_text(encoding='utf-8')
    policy = call('policy_status')
    decision = call('triage', receipt_id=receipt['receipt_id'], evidence_sha256=saved['evidence_hash'],
                    policy_revision=policy['revision'], assessment={'relevance': 'relevant', 'overlap': 'unknown',
                                                                     'requested_outcomes': ['reference']})
    assert decision['executed'] is False and [x['kind'] for x in decision['outcomes']] == ['reference']


@pytest.mark.parametrize('change,reason', [
    ({'visibility': 'unlisted'}, 'mastodon_not_public'),
    ({'id': '9'}, 'mastodon_source_mismatch'),
    ({'account': {'acct': 'wrong'}}, 'mastodon_source_mismatch'),
    ({'sensitive': True}, 'mastodon_sensitive_media_not_fetched'),
    ({'media_attachments': [dict(STATUS['media_attachments'][0], url='https://example.com/not-source.mp4')]},
     'mastodon_untrusted_attachment'),
    ({'media_attachments': [dict(STATUS['media_attachments'][0], id='1002004')]},
     'mastodon_untrusted_attachment'),
])
def test_denied_status_never_fetches_attachment(monkeypatch, tmp_path, change, reason):
    plugin = load_module(monkeypatch, tmp_path)
    video = importlib.import_module(f'{plugin.__name__}.public_video')
    social = importlib.import_module(f'{plugin.__name__}.mastodon')
    seen = []

    def request(url, **kwargs):
        seen.append(url)
        return json.dumps(dict(STATUS, **change)).encode()

    monkeypatch.setattr(video, 'request', request)
    with pytest.raises(ValueError, match=reason):
        social.fetch(URL, lambda: True)
    assert len(seen) == 1
