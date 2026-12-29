"""CPU-only speech from a generated preview WAV, under the decoder sandbox."""
from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import math
from pathlib import Path
import stat
import sys
import tempfile
import time

from .local_preview import Blocked, _run_isolated

# The child sees mounted model files, not the source media, plugin profile, or a
# model identifier it could resolve against a network service.
_WORKER = '''
import io, json, sys
sys.path.insert(0, '/deps')
from faster_whisper import WhisperModel
model = WhisperModel('/model', device='cpu', compute_type='int8', cpu_threads=2,
                     num_workers=1, local_files_only=True)
segments, info = model.transcribe(io.BytesIO(sys.stdin.buffer.read(400001)), beam_size=1,
                                  condition_on_previous_text=False, max_new_tokens=192)
print(json.dumps({'language': info.language, 'segments': [
    {'start': s.start, 'end': s.end, 'text': s.text.strip(), 'no_speech_probability': s.no_speech_prob}
    for s in segments
]}))
'''
_FILES = {'config.json': 65536, 'tokenizer.json': 8 << 20, 'vocabulary.txt': 4 << 20, 'model.bin': 180 << 20}


def _stamp(path):
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def backend(setting):
    if not isinstance(setting, str) or not setting or not Path(setting).is_absolute():
        raise Blocked('local_speech_model_not_configured')
    try:
        model = Path(setting).resolve(strict=True)
        if not model.is_dir():
            raise Blocked('local_speech_model_incomplete_or_oversize')
        files = []
        for name, limit in _FILES.items():
            path = (model / name).resolve(strict=True)
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
                raise Blocked('local_speech_model_incomplete_or_oversize')
            stamp = _stamp(path)
            checksum = hashlib.sha256()
            with path.open('rb') as file:
                remaining = info.st_size
                while remaining:
                    data = file.read(min(remaining, 262144))
                    if not data:
                        raise Blocked('local_speech_model_changed')
                    checksum.update(data)
                    remaining -= len(data)
                if file.read(1) or _stamp(path) != stamp:
                    raise Blocked('local_speech_model_changed')
            files.append((name, path, stamp, checksum.hexdigest()))
    except OSError as exc:
        raise Blocked('local_speech_model_incomplete_or_oversize') from exc
    try:
        spec = importlib.util.find_spec('faster_whisper')
        if spec is None or not spec.origin:
            raise Blocked('local_speech_package_unavailable')
        deps = Path(spec.origin).resolve(strict=True).parent.parent
        if deps.name not in {'site-packages', 'dist-packages'}:
            raise Blocked('local_speech_package_unavailable')
        distributions = {name: importlib.metadata.version(name) for name in ('faster-whisper', 'ctranslate2', 'av')}
        interpreter = Path(getattr(sys, '_base_executable', sys.executable)).resolve(strict=True)
        prefix = Path(sys.base_prefix).resolve(strict=True)
        interpreter_relative = interpreter.relative_to(prefix)
    except (OSError, ImportError, ValueError) as exc:
        raise Blocked('local_speech_package_unavailable') from exc
    revision = hashlib.sha256(json.dumps([_WORKER, distributions, list(sys.version_info[:3]),
                              [(name, digest) for name, _, _, digest in files]], sort_keys=True).encode()).hexdigest()
    return dict(revision=revision, files=files, deps=deps, prefix=prefix,
                interpreter=interpreter_relative, engine=distributions['faster-whisper'])


def transcribe(wav, duration, speech):
    if not 0 < len(wav) <= 400000 or not 0 < duration <= 12:
        raise Blocked('local_speech_audio_limit')
    if any(_stamp(path) != stamp for _, path, stamp, _ in speech['files']):
        raise Blocked('local_speech_model_changed')
    mounts = ['--ro-bind', str(speech['deps']), '/deps']
    prefix = speech['prefix']
    if prefix == Path('/usr'):
        interpreter = prefix / speech['interpreter']
    else:
        mounts += ['--ro-bind', str(prefix / 'lib'), '/runtime/lib',
                   '--ro-bind', str(prefix / speech['interpreter']), str(Path('/runtime') / speech['interpreter'])]
        interpreter = Path('/runtime') / speech['interpreter']
    for name, path, _, _ in speech['files']:
        mounts += ['--ro-bind', str(path), '/model/' + name]
    try:
        with tempfile.TemporaryFile() as audio:
            audio.write(wav)
            output = _run_isolated([str(interpreter), '-I', '-S', '-B', '-c', _WORKER], audio,
                                   time.monotonic() + 40, 12288, mounts)
        packet = json.loads(output)
        language, segments = packet['language'], packet['segments']
        if (not isinstance(language, str) or not language.isascii() or not language.isalpha()
                or len(language) > 8 or not isinstance(segments, list) or len(segments) > 24):
            raise Blocked('invalid_local_speech_result')
        end_of_last = 0.0
        for segment in segments:
            start, end, probability, text = (segment[key] for key in
                ('start', 'end', 'no_speech_probability', 'text'))
            if (not all(type(value) in (int, float) and math.isfinite(value) for value in (start, end, probability))
                    or not end_of_last <= start <= end <= duration + 0.2 or not 0 <= probability <= 1
                    or not isinstance(text, str) or not text or len(text) > 800):
                raise Blocked('invalid_local_speech_result')
            end_of_last = end
        if any(_stamp(path) != stamp for _, path, stamp, _ in speech['files']):
            raise Blocked('local_speech_model_changed')
        return dict(engine='faster-whisper', engine_version=speech['engine'], language=language,
                    audio_seconds=duration, timing_origin='decoded_audio_prefix',
                    transcript_is_unverified=True, segments=segments)
    except Blocked as exc:
        if str(exc) == 'decoder_or_sandbox_failed':
            raise Blocked('local_speech_runtime_or_sandbox_unavailable') from exc
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise Blocked('invalid_local_speech_result') from exc
