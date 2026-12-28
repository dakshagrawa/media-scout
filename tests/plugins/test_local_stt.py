"""STT contract and opt-in qualification with an installed backend; no downloads."""
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from test_media_scout_core import load_module


def modules(monkeypatch, tmp_path):
    plugin = load_module(monkeypatch, tmp_path)
    return tuple(importlib.import_module(f'{plugin.__name__}.{name}') for name in ('local_preview', 'local_stt'))


def test_absent_model_does_not_enter_sandbox_and_stops(monkeypatch, tmp_path):
    preview, stt = modules(monkeypatch, tmp_path)
    monkeypatch.setattr(stt, '_run_isolated', lambda *a: pytest.fail('an unconfigured backend ran'))
    with pytest.raises(preview.Blocked, match='local_speech_model_not_configured'):
        stt.backend('')
    with pytest.raises(preview.Blocked, match='local_speech_model_incomplete_or_oversize'):
        stt.backend(str(tmp_path / 'missing'))


def test_real_offline_speech_from_cached_video(monkeypatch, tmp_path):
    model = os.environ.get('MEDIA_SCOUT_TEST_LOCAL_MODEL')
    if not model:
        pytest.skip('set MEDIA_SCOUT_TEST_LOCAL_MODEL to an installed faster-whisper snapshot; never downloaded by tests')
    preview, stt = modules(monkeypatch, tmp_path)
    movie = tmp_path / 'speech.mp4'
    subprocess.run([shutil.which('ffmpeg') or 'ffmpeg', '-nostdin', '-v', 'error',
                    '-f', 'lavfi', '-i', 'color=c=blue:s=96x64:r=5',
                    '-f', 'lavfi', '-i', 'flite=text=The blue bicycle is parked next to the library:voice=slt',
                    '-shortest', '-c:v', 'mpeg4', '-c:a', 'aac', str(movie)], check=True, timeout=15)
    data = movie.read_bytes()
    backend = stt.backend(model)
    import hashlib
    import io
    import zipfile
    manifest, result = preview._produce(data, hashlib.sha256(data).hexdigest(), backend)
    assert manifest['transcription'] == 'segments_available' and manifest['source_verified'] is False
    assert manifest['speech_backend_revision'] == backend['revision'] and manifest['vision'] == 'not_run'
    with zipfile.ZipFile(io.BytesIO(result)) as archive:
        packet = json.loads(archive.read('transcript.json'))
        assert {'audio.wav', 'frame.png', 'transcript.json'} <= set(archive.namelist())
    assert packet['engine'] == 'faster-whisper' and packet['language'] == 'en'
    text = ' '.join(part['text'] for part in packet['segments']).casefold()
    assert 'bicycle' in text and 'library' in text, packet
    assert all(0 <= part['start'] <= part['end'] <= packet['audio_seconds'] + 0.2 for part in packet['segments'])
