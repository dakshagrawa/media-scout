"""PDF envelope and evidence controls; no network or system dependencies in CI."""
from contextlib import closing
import importlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile

import pytest

from test_media_scout_core import load_module


def test_public_pdf_is_receipt_bound_page_attributed_and_revocable(monkeypatch, tmp_path):
    plugin = load_module(monkeypatch, tmp_path)
    source = dict(platform='discord', user_id='owner', guild_id='7', parent_chat_id='8',
                  chat_id='42', thread_id='42', session_key='key')
    env = dict(PLATFORM='discord', USER_ID='owner', SCOPE_ID='7', PARENT_CHAT_ID='8',
               CHAT_ID='42', THREAD_ID='42', KEY='key')
    lookup = lambda key: env.get(key.removeprefix('HERMES_SESSION_'), '')
    monkeypatch.setitem(sys.modules, 'gateway.session_context', SimpleNamespace(
        bound_session_env=lookup, get_session_env=lambda key, default='': lookup(key) or default))
    settings = dict(owner_id='owner', guild_id='7', parent_channel_id='8', allow_local_extraction=True,
                    allow_public_video=True, allow_public_articles=True)
    ctx = SimpleNamespace(get_config=settings.get)
    url = 'https://example.org/guide.pdf'
    with closing(plugin._db()) as db:
        receipt = plugin.capture_receipt(db, 'pdf-fixture', source, url)
    transport = importlib.import_module(f'{plugin.__name__}.public_video')
    preview = importlib.import_module(f'{plugin.__name__}.local_preview')
    fetches = []
    decodes = []
    data = b'%PDF-1.7\nfixture bytes only'

    def request(target, **options):
        assert target == url and options['media_types'] == {b'application/pdf'}
        assert options['limit'] <= 4 * 1024 * 1024
        fetches.append(target)
        return data

    def decode(command, input_file, deadline, limit):
        input_file.seek(0)
        assert input_file.read() == data and command[0] == '/usr/bin/pdftotext'
        assert command[-2:] == ['-', '-'] and limit <= 128 * 1024
        decodes.append(True)
        return b'First page\f\fThird page\f'

    monkeypatch.setattr(transport, 'request', request)
    monkeypatch.setattr(preview, '_run_isolated', decode)

    def extract(**options):
        return json.loads(plugin._handler(ctx, dict(action='extract', receipt_id=receipt['receipt_id'], **options)))

    assert extract()['reason'] == 'public_acquisition_disabled' and not fetches
    settings['allow_public_pdf'] = True
    assert extract(include_transcript=True)['reason'] == 'pdf_visual_or_audio_not_applicable' and not fetches
    env['THREAD_ID'] = 'wrong'
    assert extract()['status'] == 'blocked' and not fetches
    env['THREAD_ID'] = '42'
    pdf = importlib.import_module(f'{plugin.__name__}.public_pdf')
    monkeypatch.setattr(pdf, 'available', lambda: False)
    assert extract()['reason'] == 'local_pdf_decoder_unavailable' and not fetches
    monkeypatch.setattr(pdf, 'available', lambda: True)
    result = extract()
    assert result['status'] == 'partial' and result['source_url'] == url and result['vision'] == 'not_run', result
    assert result['pdf'] == {'unverified_text': True, 'pages': [
        {'page': 1, 'text': 'First page', 'truncated': False}, {'page': 2, 'text': '', 'truncated': False},
        {'page': 3, 'text': 'Third page', 'truncated': False}]}
    with zipfile.ZipFile(Path(plugin._data_root()) / result['artifact']) as bundle:
        assert set(bundle.namelist()) == {'packet.json', 'pdf.json'}
        assert json.loads(bundle.read('pdf.json')) == result['pdf']
    monkeypatch.setattr(pdf, 'available', lambda: False)
    assert extract()['reused'] and fetches == [url] and len(decodes) == 1
    settings['allow_public_pdf'] = False
    assert extract()['status'] == 'blocked' and fetches == [url]


@pytest.mark.parametrize(('body', 'raw', 'revoked', 'reason', 'decode_expected'), [
    (b'<html>Not a PDF</html>', b'', False, 'invalid_pdf_header', False),
    (b'%PDF-1.7\n', b'', True, 'public_acquisition_disabled', False),
    (b'%PDF-1.7\n', b'\n\f\f', False, 'no_readable_pdf_text', True),
    (b'%PDF-1.7\n', b'1\f2\f3\f4\f', False, 'invalid_pdf_page_boundaries', True),
])
def test_pdf_rejects_wrong_bytes_revocation_and_unusable_text(monkeypatch, tmp_path, body, raw,
                                                            revoked, reason, decode_expected):
    plugin = load_module(monkeypatch, tmp_path)
    pdf = importlib.import_module(f'{plugin.__name__}.public_pdf')
    transport = importlib.import_module(f'{plugin.__name__}.public_video')
    enabled = True
    decodes = []

    def request(*args, **kwargs):
        nonlocal enabled
        enabled = not revoked
        return body

    def decode(*args):
        decodes.append(True)
        return raw

    monkeypatch.setattr(pdf, 'available', lambda: True)
    monkeypatch.setattr(transport, 'request', request)
    monkeypatch.setattr(pdf.local_preview, '_run_isolated', decode)
    source = pdf.identity('https://example.org/guide.pdf')
    with pytest.raises(pdf.local_preview.Blocked, match=f'^{reason}$'):
        pdf.retrieve(source, lambda: enabled)
    assert bool(decodes) is decode_expected
    assert pdf.local_preview.DECODER_SLOT.acquire(blocking=False)
    pdf.local_preview.DECODER_SLOT.release()
