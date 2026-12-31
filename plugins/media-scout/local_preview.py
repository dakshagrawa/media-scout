"""Bounded, offline preview of a receipt's registered MP4 artifact (Linux)."""
from __future__ import annotations

from contextlib import ExitStack
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import secrets
import selectors
import stat
import subprocess
import tempfile
import threading
import time
import wave
import zipfile

MAX_INPUT = 16 * 1024 * 1024
MAX_BUNDLE = 2 * 1024 * 1024
AUDIO_SECONDS = 12
VERSION = 1
MAX_VIDEO_SECONDS = 1200
TARGET_PREFIX = f'target-frame-v{VERSION}-'
TARGET_AUDIO_PREFIX = f'target-audio-v{VERSION}-'
TARGET_CACHE_LIMIT = 3
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
BIN = Path('/usr/bin')
DECODER_SLOT = threading.BoundedSemaphore(1)
OCR_SLOT = threading.BoundedSemaphore(1)
OCR_SUFFIX = '-ocr1-'
TIMELINE_SUFFIX = '-timeline1'
OCR_MEMBER_LIMIT = 16384


class Blocked(ValueError):
    pass


def _read_at(directory, name, limit, expected_size=None):
    with os.fdopen(os.open(name, READ, dir_fd=directory), 'rb') as file:
        info = os.fstat(file.fileno())
        if (not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit
                or (expected_size is not None and info.st_size != expected_size)):
            raise Blocked('artifact_size_or_type')
        data = file.read(limit + 1)
        if len(data) != info.st_size:
            raise Blocked('artifact_size_changed')
        return data


def _run_isolated(executable, snapshot, deadline, output_limit, mounts=()):
    command = [str(BIN / 'bwrap'), '--unshare-net', '--unshare-pid', '--unshare-ipc',
               '--die-with-parent', '--new-session', '--clearenv', '--ro-bind', '/usr', '/usr',
               '--symlink', 'usr/lib', '/lib', '--symlink', 'usr/lib64', '/lib64',
               '--ro-bind-try', '/etc/ld.so.cache', '/etc/ld.so.cache',
               '--ro-bind-try', '/etc/alternatives', '/etc/alternatives',
               '--dev', '/dev', '--chdir', '/', *mounts, *executable]
    snapshot.seek(0)
    return run_bounded(command, snapshot, deadline, output_limit)


def run_bounded(command, stdin, deadline, output_limit, *, error_prefix=None):
    timeout = f'{error_prefix}_timeout' if error_prefix else 'decode_timeout'
    overflow = f'{error_prefix}_output_limit' if error_prefix else 'decode_output_limit'
    failed = f'{error_prefix}_failed' if error_prefix else 'decoder_or_sandbox_failed'
    with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env={}, close_fds=True) as process, selectors.DefaultSelector() as selector:
        assert process.stdout is not None
        selector.register(process.stdout, selectors.EVENT_READ)
        output = bytearray()
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise Blocked(timeout)
                chunk = os.read(process.stdout.fileno(), min(65536, output_limit + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > output_limit:
                    raise Blocked(overflow)
            if process.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                raise Blocked(failed)
        except subprocess.TimeoutExpired as exc:
            raise Blocked(timeout) from exc
        finally:
            if process.poll() is None:
                process.kill()
    return bytes(output)


def _run(program, snapshot, flags, deadline, output_limit):
    return _run_isolated([str(BIN / program), '-v', 'error', '-max_alloc', '67108864', *flags],
                         snapshot, deadline, output_limit)


def _produce(data, digest, speech=None, *, acquisition=None, sample_timeline=False, frame_seek_ms=None,
             audio_seek_ms=None, speech_authorized=None):
    if not all((BIN / name).is_file() for name in ('bwrap', 'ffprobe', 'ffmpeg')):
        raise Blocked('sandbox_or_ffmpeg_not_installed')
    deadline = time.monotonic() + 20
    # No filename, URL, subprocess environment, external track reference, or network
    # reaches the decoder. It sees only the already verified, seekable snapshot on fd 0.
    restricted = ['-protocol_whitelist', 'fd', '-f', 'mov', '-enable_drefs', '0',
                  '-probesize', '5242880', '-analyzeduration', '5000000']
    with tempfile.TemporaryFile() as snapshot:
        snapshot.write(data)
        metadata = json.loads(_run('ffprobe', snapshot, [*restricted, '-i', 'fd:', '-of', 'json',
            '-show_entries', 'format=duration:stream=index,codec_type,width,height:stream_disposition=attached_pic'],
            deadline, 65536))
        duration = float(metadata['format']['duration'])
        if not math.isfinite(duration) or not 0 < duration <= MAX_VIDEO_SECONDS:
            raise Blocked('duration_outside_preview_limit')
        targeted = frame_seek_ms is not None
        audio_only = audio_seek_ms is not None
        if targeted and frame_seek_ms / 1000 >= duration:
            raise Blocked('frame_seek_outside_duration')
        if audio_only and audio_seek_ms / 1000 >= duration:
            raise Blocked('audio_seek_outside_duration')
        streams = metadata.get('streams', [])
        video = next((s for s in streams if s.get('codec_type') == 'video'
                      and not s.get('disposition', {}).get('attached_pic')), None)
        audio = next((s for s in streams if s.get('codec_type') == 'audio'), None)
        if video and not audio_only and not all(0 < video.get(k, 0) <= 4096 for k in ('width', 'height')):
            raise Blocked('frame_dimensions_outside_preview_limit')
        artifacts = {}
        if targeted and not video:
            raise Blocked('target_frame_no_video_track')
        if audio_only and not audio:
            raise Blocked('target_audio_no_audio_track')
        coverage = {'duration_seconds': duration, 'frame': 'not_requested' if audio_only else 'no_video_track',
                    'audio': 'not_requested' if targeted else 'no_audio_track'}
        input_flags = ['-nostdin', '-threads', '1', '-filter_threads', '1']
        common = [*input_flags, *restricted, '-i', 'fd:']
        if video and not audio_only:
            positions = [('frame.png', 0.0, 768 * 1024)]
            if targeted:
                positions = [('frame.png', frame_seek_ms / 1000, 768 * 1024)]
            elif sample_timeline and duration >= 0.8:
                positions.extend((name, round(duration * fraction, 3), 320 * 1024)
                    for name, fraction in (('frame-middle.png', 0.5), ('frame-later.png', 0.8)))
            samples = []
            for name, position, limit in positions:
                sample = {'seek_seconds': position}
                seek = [*input_flags, '-ss', str(position), *restricted, '-i', 'fd:'] if position else common
                try:
                    frame = _run('ffmpeg', snapshot, [*seek, '-map', f"0:{int(video['index'])}",
                        '-frames:v', '1', '-vf', 'scale=384:384:force_original_aspect_ratio=decrease',
                        '-threads', '1', '-c:v', 'png', '-f', 'image2pipe', 'pipe:1'], deadline, limit)
                    if not frame.startswith(b'\x89PNG\r\n\x1a\n'):
                        raise Blocked('frame_unavailable')
                    artifacts[name] = frame
                    sample.update(artifact=name, status='decoded')
                except Blocked as exc:
                    if targeted:
                        raise
                    sample.update(status='unavailable', reason=str(exc))
                samples.append(sample)
            if sample_timeline or targeted:
                coverage.update(video_samples=samples, video_sample_time_basis='requested_seek_not_frame_pts',
                                frame='sampled_only' if artifacts else 'no_samples_decoded')
            else:
                coverage['frame'] = 'first_decoded_frame_only' if artifacts else samples[0]['reason']
        if audio and not targeted:
            try:
                audio_flags = ([*input_flags, '-ss', str(audio_seek_ms / 1000), *restricted, '-i', 'fd:']
                               if audio_only else common)
                pcm = _run('ffmpeg', snapshot, [*audio_flags, '-map', f"0:{int(audio['index'])}",
                    '-t', str(AUDIO_SECONDS), '-ac', '1', '-ar', '16000', '-f', 's16le', 'pipe:1'],
                    deadline, AUDIO_SECONDS * 32000)
                if not pcm or len(pcm) % 2:
                    raise Blocked('audio_unavailable')
                wav = io.BytesIO()
                with wave.open(wav, 'wb') as output:
                    output.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                    output.writeframes(pcm)
                artifacts['audio.wav'] = wav.getvalue()
                coverage['audio'] = 'decoded_window_only' if audio_only else 'decoded_prefix_only'
                coverage['audio_seconds'] = len(pcm) / 32000
                if audio_only:
                    coverage.update(audio_seek_seconds=audio_seek_ms / 1000,
                                    audio_seek_time_basis='requested_seek_not_source_pts')
            except Blocked as exc:
                if audio_only:
                    raise
                coverage['audio'] = str(exc)
    if not artifacts:
        raise Blocked('no_usable_audio_or_frame')
    manifest = dict(version=VERSION, input_sha256=digest, method='local_sandboxed_ffmpeg',
                    source_verified=False, transcription='not_run', ocr='not_run', vision='not_run',
                    coverage=coverage, members=list(artifacts))
    if speech:
        _transcribe(manifest, artifacts, speech, speech_authorized, audio_seek_ms)
    if acquisition:
        manifest.update(acquisition)
    return manifest, _pack(manifest, artifacts)


def _transcribe(manifest, artifacts, speech, authorized, audio_seek_ms):
    from . import local_stt

    manifest['speech_backend_revision'] = speech['revision']
    if 'audio.wav' not in artifacts:
        manifest['transcription'] = 'audio_unavailable'
        return
    if authorized is not None and not authorized():
        raise Blocked('local_speech_authorization_changed')
    transcript = local_stt.transcribe(artifacts['audio.wav'], manifest['coverage']['audio_seconds'], speech)
    if audio_seek_ms is not None:
        transcript.update(timing_origin='decoded_audio_window', requested_source_seek_ms=audio_seek_ms)
    manifest['transcription'] = 'segments_available' if transcript['segments'] else 'no_segments_detected'
    manifest['speech_segments'] = len(transcript['segments'])
    artifacts['transcript.json'] = json.dumps(transcript, ensure_ascii=True).encode()
    manifest['members'] = list(artifacts)


def _reuse_audio_window(manifest, payload, speech, authorized, seek):
    # This is the exact receipt-bound base ZIP from the reserved targeted lane.
    if (manifest.get('members') != ['audio.wav'] or manifest.get('transcription') != 'not_run'
            or manifest.get('method') != 'local_sandboxed_ffmpeg' or manifest.get('source_verified') is not False
            or manifest['coverage'].get('audio') != 'decoded_window_only'):
        raise Blocked('preview_manifest_mismatch')
    with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
        if sorted(bundle.namelist()) != ['audio.wav', 'packet.json'] or bundle.getinfo('audio.wav').file_size > 400000:
            raise Blocked('preview_manifest_mismatch')
        artifacts = {'audio.wav': bundle.read('audio.wav')}
    return _enrich_cached_speech(manifest, artifacts, speech, authorized, seek)


def _reuse_public_video_prefix(manifest, payload, speech, authorized):
    members = manifest.get('members')
    limits = {'audio.wav': 400000, 'frame.png': 768 * 1024,
              'frame-middle.png': 320 * 1024, 'frame-later.png': 320 * 1024}
    if (type(members) is not list or not 1 <= len(members) <= len(limits)
            or not all(isinstance(name, str) and name in limits for name in members)
            or len(set(members)) != len(members) or manifest.get('transcription') != 'not_run'
            or manifest.get('method') != 'local_sandboxed_ffmpeg'
            or ('audio.wav' in members and manifest['coverage'].get('audio') != 'decoded_prefix_only')):
        raise Blocked('preview_manifest_mismatch')
    with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
        if (sorted(bundle.namelist()) != sorted(['packet.json', *members])
                or any(not 0 < bundle.getinfo(name).file_size <= limits[name] for name in members)):
            raise Blocked('preview_manifest_mismatch')
        artifacts = {name: bundle.read(name) for name in members}
    return _enrich_cached_speech(manifest, artifacts, speech, authorized, None)


def _enrich_cached_speech(manifest, artifacts, speech, authorized, seek):
    if not DECODER_SLOT.acquire(blocking=False):
        raise Blocked('local_decoder_busy')
    try:
        _transcribe(manifest, artifacts, speech, authorized, seek)
    finally:
        DECODER_SLOT.release()
    manifest['transcript_input_reused'] = 'audio.wav' in artifacts
    return manifest, _pack(manifest, artifacts)


def _pack(manifest, artifacts):
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, 'w') as archive:
        archive.writestr('packet.json', json.dumps(manifest))
        for name, content in artifacts.items():
            archive.writestr(name, content)
    return payload.getvalue()


def _add_ocr(manifest, payload, authorized, ocr_revision):
    from .local_ocr import MAX_PNG, recognize

    if not OCR_SLOT.acquire(blocking=False):
        raise Blocked('local_ocr_busy')
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
            artifacts = {name: bundle.read(name) for name in manifest['members']}
        candidates = [name for name in artifacts if name.endswith('.png')]
        count = len(candidates)
        selected = candidates if count <= 4 else [candidates[i * (count - 1) // 3] for i in range(4)]
        results = []
        for name in selected:
            if not authorized():
                raise Blocked('local_extraction_disabled')
            candidate = artifacts[name]
            record = recognize(candidate) if len(candidate) <= MAX_PNG else {'status': 'input_limit', 'text': ''}
            text = record['text']
            # Preserve layout but not control sequences or invisible formatting.
            text = ''.join(c for c in text if c in '\n\t' or c.isprintable())
            results.append({'artifact': name, 'status': record['status'], 'text': text[:512],
                            'truncated': len(text) > 512})
        artifacts['ocr.json'] = json.dumps(dict(unverified_text=True, samples=results), ensure_ascii=False).encode('utf-8')
        if len(artifacts['ocr.json']) > OCR_MEMBER_LIMIT:
            raise Blocked('ocr_output_limit')
        status = ('sample_text_available' if any(item['text'] for item in results) else
                  'no_sample_text' if selected else 'no_decoded_visuals')
        manifest = {**manifest, 'ocr': status, 'ocr_revision': ocr_revision,
                    'ocr_method': 'tesseract_eng', 'ocr_uninspected': [x for x in candidates if x not in selected],
                    'members': list(artifacts)}
        return manifest, _pack(manifest, artifacts)
    finally:
        OCR_SLOT.release()


def _registered_slides(db, media, prefix, slides):
    from .local_images import MAX_SLIDES, MAX_INPUT as MAX_SLIDE_INPUT
    if (type(slides) is not list or not 1 <= len(slides) <= MAX_SLIDES
            or not any(value is not None for value in slides)):
        raise Blocked('ordered_registered_slides_required')
    items = []
    total = 0
    now = int(time.time())
    for digest in slides:
        if digest is None:
            items.append(None)
            continue
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            raise Blocked('invalid_slide_digest')
        rows = db.execute('''SELECT path,size FROM cache_files WHERE media_id=? AND kind='cache'
            AND sha256=? AND expires_at>? AND substr(path,1,?)=? ORDER BY path LIMIT 16''',
                          (media, digest, now, len(prefix), prefix))
        match = next((r for r in rows if re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._-]{0,190}\.(?:png|jpe?g)',
                                                     r[0][len(prefix):], re.I)), None)
        if match is None:
            raise Blocked('registered_image_required')
        if not 0 < match[1] <= MAX_SLIDE_INPUT:
            raise Blocked('slide_input_limit')
        total += match[1]
        if total > MAX_INPUT:
            raise Blocked('aggregate_slide_input_limit')
        items.append((*match, digest))
    return items


def _produce_social(source_url, authorized, speech, acquisition):
    from . import local_images, mastodon

    is_video, blobs, provenance = mastodon.fetch(source_url, authorized)
    acquisition = {**acquisition, **provenance, 'fetched_at': int(time.time())}
    if is_video:
        if not DECODER_SLOT.acquire(blocking=False):
            raise Blocked('local_decoder_busy')
        try:
            return _produce(blobs[0], provenance['attachments'][0]['sha256'], speech,
                            acquisition=acquisition, sample_timeline=True, speech_authorized=authorized)
        finally:
            DECODER_SLOT.release()
    coverage, artifacts = local_images.prepare(blobs)
    if not artifacts:
        raise Blocked('no_decodable_slides')
    coverage['order'] = 'mastodon_status_attachment_list'
    digest = hashlib.sha256(''.join(a['sha256'] for a in provenance['attachments']).encode('ascii')).hexdigest()
    manifest = dict(version=VERSION, input_sha256=digest, input_digest_kind='ordered_sha256_list',
                    method='local_ordered_images', vision='not_run', ocr='not_run',
                    transcription='not_applicable', coverage=coverage, members=list(artifacts),
                    speech_backend_revision=speech and speech['revision'], **acquisition)
    return manifest, _pack(manifest, artifacts)


def _public_source(url):
    from . import public_article, public_image, public_pdf
    from .sources import MASTODON_STATUS

    social = bool(MASTODON_STATUS.fullmatch(url))
    article = not social and public_article.identity(url) is not None
    pdf = public_pdf.identity(url) if not (social or article) else None
    image = public_image.identity(url) if not (social or article or pdf) else None
    kind = 'social' if social else 'article' if article else 'pdf' if pdf else 'image' if image else 'video'
    return kind, social, article, pdf, image


def extract(db, root, args, owner, origin, authorized, model_dir=None, *, public=False, public_policy=None):
    """Prepare a preview from the receipt URL or its separately registered local bytes."""
    receipt_id, digest = args.get('receipt_id'), args.get('artifact_sha256')
    carousel = 'slide_sha256s' in args
    targeted = 'frame_seek_ms' in args
    frame_seek_ms = args.get('frame_seek_ms')
    audio_only = 'audio_seek_ms' in args
    audio_seek_ms = args.get('audio_seek_ms')
    timeline = args.get('sample_timeline', False)
    try:
        if not authorized():
            raise Blocked('local_extraction_disabled')
        if not isinstance(receipt_id, str) or not re.fullmatch(r'[0-9a-f]{32}', receipt_id):
            raise Blocked('exact_receipt_required')
        if type(timeline) is not bool:
            raise Blocked('invalid_sample_timeline')
        if timeline and (not public or carousel or targeted or audio_only or 'artifact_sha256' in args):
            raise Blocked('timeline_requires_direct_public_mp4')
        if audio_only:
            if type(audio_seek_ms) is not int or not 0 <= audio_seek_ms < MAX_VIDEO_SECONDS * 1000:
                raise Blocked('invalid_audio_seek_ms')
            if public or carousel or targeted or args.get('include_ocr') is True:
                raise Blocked('audio_seek_requires_registered_mp4_without_frames_or_ocr')
        if targeted:
            if not isinstance(frame_seek_ms, int) or isinstance(frame_seek_ms, bool) or not 0 <= frame_seek_ms < MAX_VIDEO_SECONDS * 1000:
                raise Blocked('invalid_frame_seek_ms')
            if public or carousel or args.get('include_transcript') is True:
                raise Blocked('frame_seek_requires_registered_mp4_without_transcript')
        if carousel and (public or 'artifact_sha256' in args or args.get('include_transcript') is True):
            raise Blocked('choose_one_extraction_input')
        if not public and not carousel and (not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
            raise Blocked('exact_receipt_and_registered_artifact_required')
        # Telegram commands are bound to a bot and private chat, not to a guild
        # parent or topic. Other callers still require every legacy anchor.
        threadless = (public and len(origin) == 6 and origin[0] == 'telegram' and origin[2] == origin[4] == ''
                      and all(origin[i] for i in (1, 3, 5)))
        if not origin or (not all(origin) and not threadless):
            raise Blocked('trusted_origin_required')
        receipt = db.execute('''SELECT media_id,source_url,platform,guild_id,parent_channel_id,chat_id,thread_id,session_key
            FROM receipts WHERE receipt_id=? AND owner_id=?''', (receipt_id, owner)).fetchone()
        if not receipt or receipt[2:] != origin:
            raise Blocked('receipt_origin_not_authorized')
        media_id, source_url = receipt[:2]
        social = False
        article = False
        pdf_source = None
        image_source = None
        if public:
            from . import public_article, public_image, public_pdf

            kind, social, article, pdf_source, image_source = _public_source(source_url)
            if timeline and kind != 'video':
                raise Blocked('timeline_requires_direct_public_mp4')
            base_authorized = authorized
            authorized = lambda: base_authorized() and public_policy is not None and public_policy(kind)
            if not authorized():
                raise Blocked('public_acquisition_disabled')
            if article and (args.get('include_transcript') is True or args.get('include_ocr') is True):
                raise Blocked('article_visual_or_audio_not_applicable')
            if pdf_source and (args.get('include_transcript') is True or args.get('include_ocr') is True):
                raise Blocked('pdf_visual_or_audio_not_applicable')
            if image_source and args.get('include_transcript') is True:
                raise Blocked('image_audio_not_applicable')
            if image_source and 'artifact_sha256' in args:
                raise Blocked('choose_one_extraction_input')
        if not re.fullmatch(r'[0-9a-f]{24}', media_id):
            raise Blocked('invalid_receipt_media')
        prefix = f'cache/{media_id}/'
        registered = None if public or carousel else db.execute('''SELECT path,size FROM cache_files WHERE media_id=? AND kind='cache'
            AND sha256=? AND expires_at>? AND substr(path,1,?)=? AND path LIKE '%.mp4'
            ORDER BY path LIMIT 1''', (media_id, digest, int(time.time()), len(prefix), prefix)).fetchone()
        if not public and not carousel and (not registered or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._-]{0,190}\.mp4', registered[0][len(prefix):])):
            raise Blocked('registered_mp4_required')
        slide_items = _registered_slides(db, media_id, prefix, args['slide_sha256s']) if carousel else []
        if carousel:
            digest = hashlib.sha256(json.dumps(args['slide_sha256s'], separators=(',', ':')).encode()).hexdigest()
        speech = None
        if args.get('include_transcript') is True:
            from . import local_stt
            speech = local_stt.backend(model_dir)
        suffix = '-' + speech['revision'] if speech else ''
        wants_ocr = args.get('include_ocr') is True
        ocr_revision = None
        if wants_ocr:
            from . import local_ocr
            ocr_revision = local_ocr.revision()
        use_ocr = ocr_revision is not None
        ocr_suffix = OCR_SUFFIX + ocr_revision if ocr_revision else ''
        suffix += ocr_suffix
        public_stem = f'public-v{VERSION}-{receipt_id}' + (TIMELINE_SUFFIX if timeline else '')
        name = (f'{public_stem}{suffix}.zip' if public
                else f'ordered-v{VERSION}-{receipt_id}-{digest}{ocr_suffix}.zip' if carousel
                else f'{TARGET_PREFIX}{receipt_id}-{digest}-{frame_seek_ms}{ocr_suffix}.zip' if targeted
                else f'{TARGET_AUDIO_PREFIX}{receipt_id}-{digest}-{audio_seek_ms}{suffix}.zip' if audio_only
                else f'preview-v{VERSION}-{digest}{suffix}.zip')
        relative = prefix + name
        bundle_limit = MAX_BUNDLE + 32768 if carousel or social else MAX_BUNDLE
        if use_ocr:
            bundle_limit += OCR_MEMBER_LIMIT + 2048
        if public:
            acquisition = dict(acquisition=('mastodon_social_status_api' if social else
                                           'public_static_html' if article else
                                           'public_pdf_https' if pdf_source else
                                           'public_still_image_https' if image_source else 'direct_public_https'),
                               source_verified=True, source_url=source_url,
                               receipt_id=receipt_id, provenance='validated_tls_endpoint_not_creator_claim',
                               fetched_at=None)
            if timeline:
                acquisition['sample_timeline'] = True
        with ExitStack() as stack:
            rootfd = os.open(root, DIR)
            stack.callback(os.close, rootfd)
            if public:
                try:
                    os.mkdir('cache', mode=0o700, dir_fd=rootfd)
                except FileExistsError:
                    pass
            cache = os.open('cache', DIR, dir_fd=rootfd)
            stack.callback(os.close, cache)
            if public:
                try:
                    os.mkdir(media_id, mode=0o700, dir_fd=cache)
                except FileExistsError:
                    pass
            item = os.open(media_id, DIR, dir_fd=cache)
            stack.callback(os.close, item)
            lock = os.open('.preview.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=item)
            stack.callback(os.close, lock)
            if not stat.S_ISREG(os.fstat(lock).st_mode):
                raise Blocked('unsafe_preview_lock')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Blocked('item_extraction_in_progress') from exc
            if carousel:
                inputs = []
                for entry in slide_items:
                    if entry is None:
                        inputs.append(None)
                        continue
                    path, size, slide_hash = entry
                    value = _read_at(item, path[len(prefix):], size, size)
                    if hashlib.sha256(value).hexdigest() != slide_hash:
                        raise Blocked('registered_artifact_changed')
                    inputs.append(value)
            elif not public:
                assert registered is not None
                data = _read_at(item, registered[0][len(prefix):], MAX_INPUT, registered[1])
                if hashlib.sha256(data).hexdigest() != digest:
                    raise Blocked('registered_artifact_changed')
            cached = db.execute('''SELECT size,sha256,expires_at FROM cache_files WHERE path=? AND media_id=? AND kind='cache' ''',
                                (relative, media_id)).fetchone()
            if targeted or audio_only:
                cache_kind, cache_prefix = ('audio', TARGET_AUDIO_PREFIX) if audio_only else ('frame', TARGET_PREFIX)
                if cached and cached[2] <= int(time.time()):
                    raise Blocked(f'targeted_{cache_kind}_cache_expired')
                if not cached and db.execute('''SELECT COUNT(*) FROM cache_files WHERE media_id=? AND kind='cache'
                            AND path GLOB ?''', (media_id, prefix + cache_prefix + '*.zip')).fetchone()[0] >= TARGET_CACHE_LIMIT:
                    raise Blocked(f'targeted_{cache_kind}_cache_limit')
            # Enrich an exact base bundle without acquiring or decoding again.
            audio_base = public_speech_base = False
            base, base_name = None, name

            def find_base(candidate):
                return db.execute('''SELECT size,sha256 FROM cache_files WHERE path=? AND media_id=?
                                     AND kind='cache' AND expires_at>?''',
                                  (prefix + candidate, media_id, int(time.time()))).fetchone()

            if not cached:
                if (public or targeted) and use_ocr:
                    base_name = name.removesuffix(ocr_suffix + '.zip') + '.zip'
                    base = find_base(base_name)
                if not base and audio_only and speech is not None:
                    base_name = f'{TARGET_AUDIO_PREFIX}{receipt_id}-{digest}-{audio_seek_ms}.zip'
                    base = find_base(base_name)
                    audio_base = base is not None
                if not base and public and kind == 'video' and speech is not None:
                    base_name = f'{public_stem}.zip'
                    base = find_base(base_name)
                    public_speech_base = base is not None
            if cached or base:
                registered_bundle = cached or base
                payload = _read_at(item, name if cached else base_name, bundle_limit, registered_bundle[0])
                if hashlib.sha256(payload).hexdigest() != registered_bundle[1]:
                    raise Blocked('preview_bundle_changed')
                with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                    if archive.getinfo('packet.json').file_size > (16384 if social or use_ocr else 4096):
                        raise Blocked('preview_manifest_limit')
                    manifest = json.loads(archive.read('packet.json'))
                if public:
                    if any(manifest.get(key) != value for key, value in acquisition.items() if key != 'fetched_at'):
                        raise Blocked('preview_provenance_mismatch')
                    digest = manifest.get('input_sha256')
                    if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
                        raise Blocked('preview_provenance_mismatch')
                digest_key = 'ordered_inputs_sha256' if carousel else 'input_sha256'
                expected_speech = None if audio_base or public_speech_base or not speech else speech['revision']
                if (manifest.get('version') != VERSION or manifest.get(digest_key) != digest
                        or manifest.get('speech_backend_revision') != expected_speech):
                    raise Blocked('preview_manifest_mismatch')
                if manifest.get('ocr_revision') != (ocr_revision if cached else None):
                    raise Blocked('preview_ocr_revision_mismatch')
                if carousel and (manifest.get('slide_sha256s') != args['slide_sha256s']
                                 or manifest.get('receipt_id') != receipt_id):
                    raise Blocked('preview_provenance_mismatch')
                if targeted and (manifest.get('frame_seek_ms') != frame_seek_ms or manifest.get('receipt_id') != receipt_id
                                 or manifest.get('source_url') != source_url):
                    raise Blocked('preview_provenance_mismatch')
                if audio_only and (manifest.get('audio_seek_ms') != audio_seek_ms or manifest.get('receipt_id') != receipt_id
                                   or manifest.get('source_url') != source_url):
                    raise Blocked('preview_provenance_mismatch')
                if audio_base:
                    manifest, payload = _reuse_audio_window(manifest, payload, speech, authorized, audio_seek_ms)
                elif public_speech_base:
                    manifest, payload = _reuse_public_video_prefix(manifest, payload, speech, authorized)
            elif carousel:
                from .local_images import prepare
                if not authorized():
                    raise Blocked('local_extraction_disabled')
                coverage, artifacts = prepare(inputs)
                coverage['order'] = 'caller_supplied_not_verified'
                manifest = dict(version=VERSION, ordered_inputs_sha256=digest, method='local_ordered_images',
                                slide_sha256s=args['slide_sha256s'], receipt_id=receipt_id,
                                source_url=source_url, source_verified=False, vision='not_run',
                                transcription='not_applicable', ocr='not_run', coverage=coverage,
                                members=list(artifacts))
                if not artifacts:
                    return {**manifest, 'status': 'blocked', 'reason': 'no_decodable_slides'}
                payload = _pack(manifest, artifacts)
            elif social:
                manifest, payload = _produce_social(source_url, authorized, speech, acquisition)
            elif article:
                if not authorized():
                    raise Blocked('public_acquisition_disabled')
                data, text, canonical_url = public_article.retrieve(source_url)
                encoded = json.dumps(text, ensure_ascii=False).encode('utf-8')
                if len(encoded) > public_article.MAX_RESULT:
                    raise Blocked('article_result_limit')
                manifest = dict(version=VERSION, input_sha256=hashlib.sha256(data).hexdigest(),
                                method='static_html_text', canonical_url=canonical_url, transcription='not_applicable',
                                vision='not_run', ocr='not_run', members=['article.json'], **acquisition)
                manifest['fetched_at'] = int(time.time())
                manifest['coverage'] = {'text': 'static_html_only', 'region': text['region'],
                                        'truncated': text['truncated'], 'links_followed': 0}
                payload = _pack(manifest, {'article.json': encoded})
            elif pdf_source:
                data, text = public_pdf.retrieve(pdf_source, authorized)
                encoded = json.dumps(text, ensure_ascii=False).encode('utf-8')
                if len(encoded) > public_pdf.MAX_RESULT:
                    raise Blocked('pdf_result_limit')
                manifest = dict(version=VERSION, input_sha256=hashlib.sha256(data).hexdigest(),
                                method='poppler_text_layer', canonical_url=pdf_source.canonical_url,
                                transcription='not_applicable', vision='not_run', ocr='not_run',
                                members=['pdf.json'], **acquisition)
                manifest['fetched_at'] = int(time.time())
                manifest['coverage'] = {'text': 'first_pages_text_layer_only', 'page_limit': public_pdf.PAGES,
                                        'pages_returned': len(text['pages']), 'total_pages': None}
                payload = _pack(manifest, {'pdf.json': encoded})
            elif image_source:
                from .local_images import prepare
                data = public_image.retrieve(image_source, authorized)
                coverage, artifacts = prepare([data])
                coverage['visual'] = 'single_image_first_frame_only'
                if not artifacts:
                    return dict(status='blocked', reason='no_decodable_public_image', coverage=coverage)
                acquisition['fetched_at'] = int(time.time())
                manifest = dict(version=VERSION, input_sha256=hashlib.sha256(data).hexdigest(),
                                method='public_image_local_preview', canonical_url=image_source.canonical_url,
                                transcription='not_applicable', vision='not_run', ocr='not_run',
                                coverage=coverage, members=list(artifacts), **acquisition)
                payload = _pack(manifest, artifacts)
            else:
                if not DECODER_SLOT.acquire(blocking=False):
                    raise Blocked('local_decoder_busy')
                try:
                    if not authorized():
                        raise Blocked('local_extraction_disabled')
                    if public:
                        from .public_video import fetch
                        data = fetch(source_url)
                        if not authorized():
                            raise Blocked('public_video_authorization_changed')
                        digest = hashlib.sha256(data).hexdigest()
                        acquisition['fetched_at'] = int(time.time())
                        manifest, payload = _produce(data, digest, speech, acquisition=acquisition, sample_timeline=timeline,
                                                     speech_authorized=authorized)
                    elif targeted:
                        manifest, payload = _produce(data, digest, frame_seek_ms=frame_seek_ms,
                            acquisition=dict(receipt_id=receipt_id, source_url=source_url, frame_seek_ms=frame_seek_ms))
                    elif audio_only:
                        manifest, payload = _produce(data, digest, speech, audio_seek_ms=audio_seek_ms,
                            speech_authorized=authorized,
                            acquisition=dict(receipt_id=receipt_id, source_url=source_url, audio_seek_ms=audio_seek_ms))
                    else:
                        manifest, payload = (_produce(data, digest, speech, speech_authorized=authorized)
                                             if speech else _produce(data, digest))
                finally:
                    DECODER_SLOT.release()
            if not cached:
                if use_ocr:
                    manifest, payload = _add_ocr(manifest, payload, authorized, ocr_revision)
                    if local_ocr.revision() != ocr_revision:
                        raise Blocked('local_ocr_runtime_changed')
                if not 0 < len(payload) <= bundle_limit:
                    raise Blocked('preview_bundle_limit')
                db.execute('BEGIN IMMEDIATE')
                published = False
                created = False
                committing = False
                temp = f'.preview-{secrets.token_hex(12)}.tmp'
                try:
                    if not authorized() or (registered is not None and not db.execute('''SELECT 1 FROM cache_files
                            WHERE path=? AND media_id=? AND kind='cache' AND sha256=? AND size=? AND expires_at>?''',
                            (registered[0], media_id, digest, registered[1], int(time.time()))).fetchone()):
                        raise Blocked('preview_authorization_or_input_registration_changed')
                    if carousel and _registered_slides(db, media_id, prefix, args['slide_sha256s']) != slide_items:
                        raise Blocked('preview_authorization_or_input_registration_changed')
                    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=item)
                    created = True
                    with os.fdopen(fd, 'wb') as file:
                        file.write(payload)
                        file.flush()
                        os.fsync(file.fileno())
                    if not authorized():
                        raise Blocked('preview_authorization_changed')
                    os.link(temp, name, src_dir_fd=item, dst_dir_fd=item, follow_symlinks=False)
                    published = True
                    db.execute('''INSERT INTO cache_files(path,sha256,size,expires_at,media_id,kind)
                        VALUES(?,?,?,?,?,'cache')''',
                        (relative, hashlib.sha256(payload).hexdigest(), len(payload), int(time.time()) + 604800, media_id))
                    # Once commit was attempted, retain the artifact on uncertainty;
                    # a subsequent call verifies its row and never overwrites it.
                    committing = True
                    db.commit()
                except Exception:
                    db.rollback()
                    if published and not committing:
                        os.unlink(name, dir_fd=item)
                    raise
                finally:
                    if created:
                        try:
                            os.unlink(temp, dir_fd=item)
                        except FileNotFoundError:
                            pass
            if not authorized():
                raise Blocked('local_extraction_disabled')
        result = {**manifest, 'status': 'partial', 'media_id': media_id, 'receipt_id': receipt_id,
                  'source_url': source_url, 'artifact': relative, 'reused': bool(cached)}
        if public or carousel or targeted or audio_only:
            result['extraction_sha256'] = hashlib.sha256(payload).hexdigest()
        if 'transcript.json' in manifest['members']:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                if archive.getinfo('transcript.json').file_size > 16384:
                    raise Blocked('transcript_output_limit')
                result['transcript'] = json.loads(archive.read('transcript.json'))
        if wants_ocr and not use_ocr:
            result['ocr'] = 'unavailable'
        if use_ocr:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                if archive.getinfo('ocr.json').file_size > OCR_MEMBER_LIMIT:
                    raise Blocked('ocr_output_limit')
                result['ocr_result'] = json.loads(archive.read('ocr.json'))
        if article:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                if archive.getinfo('article.json').file_size > public_article.MAX_RESULT:
                    raise Blocked('article_result_limit')
                result['article'] = json.loads(archive.read('article.json'))
        if pdf_source:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                if archive.getinfo('pdf.json').file_size > public_pdf.MAX_RESULT:
                    raise Blocked('pdf_result_limit')
                result['pdf'] = json.loads(archive.read('pdf.json'))
        return result
    except Blocked as exc:
        return {'status': 'blocked', 'reason': str(exc)}
    except (OSError, ValueError, KeyError, TypeError, zipfile.BadZipFile):
        return {'status': 'blocked', 'reason': 'unavailable_or_invalid_local_artifact'}


def verified_link(db, root, owner, origin, media, receipt, digest, *, public_only=False, article_text=False, pdf_page=None):
    """Link one receipt-owned, immutable derived bundle to a Scout summary."""
    if (not isinstance(receipt, str) or not re.fullmatch(r'[0-9a-f]{32}', receipt)
            or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
        raise Blocked('exact extraction receipt and digest required')
    row = db.execute('''SELECT source_url,platform,guild_id,parent_channel_id,chat_id,thread_id,session_key
        FROM receipts WHERE receipt_id=? AND owner_id=? AND media_id=?''', (receipt, owner, media)).fetchone()
    if not origin or not row or row[1:] != origin:
        raise Blocked('extraction receipt origin not authorized')
    prefix = f'cache/{media}/'
    rows = db.execute('''SELECT path,size FROM cache_files WHERE media_id=? AND sha256=? AND kind='cache'
        AND expires_at>? AND (path GLOB ? OR path GLOB ? OR path GLOB ? OR path GLOB ?) ORDER BY path LIMIT 16''',
        (media, digest, int(time.time()), prefix + f'public-v*-{receipt}*.zip',
         prefix + f'ordered-v*-{receipt}-*.zip', prefix + f'{TARGET_PREFIX}{receipt}-*.zip',
         prefix + f'{TARGET_AUDIO_PREFIX}{receipt}-*.zip'))
    record = next((record for record in rows if re.fullmatch(
        rf'(?:public-v{VERSION}-{receipt}(?:{TIMELINE_SUFFIX})?(?:-[0-9a-f]{{16,64}})?|ordered-v{VERSION}-{receipt}-[0-9a-f]{{64}}'
        rf'|{TARGET_PREFIX}{receipt}-[0-9a-f]{{64}}-[0-9]{{1,7}})(?:{OCR_SUFFIX}[0-9a-f]{{24}})?\.zip'
        rf'|{TARGET_AUDIO_PREFIX}{receipt}-[0-9a-f]{{64}}-[0-9]{{1,7}}(?:-[0-9a-f]{{64}})?\.zip',
        record[0][len(prefix):])), None)
    if not record:
        raise Blocked('extraction bundle unavailable')
    path, size = record
    public_base = f'{prefix}public-v{VERSION}-{receipt}'
    timeline_base = path == f'{public_base}{TIMELINE_SUFFIX}.zip'
    if public_only and path != f'{public_base}.zip' and not (timeline_base and not article_text and pdf_page is None):
        raise Blocked('extraction bundle unavailable')
    try:
        with ExitStack() as stack:
            fd = os.open(root, DIR)
            stack.callback(os.close, fd)
            for subdir in ('cache', media):
                fd = os.open(subdir, DIR, dir_fd=fd)
                stack.callback(os.close, fd)
            payload = _read_at(fd, path[len(prefix):], MAX_BUNDLE + 32768 + OCR_MEMBER_LIMIT + 2048, size)
        if hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError('digest mismatch')
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            if archive.getinfo('packet.json').file_size > 16384:
                raise ValueError('invalid manifest size')
            manifest = json.loads(archive.read('packet.json'))
            if (manifest['receipt_id'] != receipt or manifest['source_url'] != row[0]
                    or manifest['version'] != VERSION or (public_only and manifest.get('source_verified') is not True)):
                raise ValueError('invalid receipt binding')
            if path.startswith(prefix + f'public-v{VERSION}-{receipt}{TIMELINE_SUFFIX}') and (
                    manifest.get('sample_timeline') is not True or manifest.get('acquisition') != 'direct_public_https'
                    or manifest.get('method') != 'local_sandboxed_ffmpeg' or manifest.get('source_verified') is not True
                    or _public_source(row[0])[0] != 'video'):
                raise ValueError('invalid timeline binding')
            if public_only and timeline_base and (manifest.get('speech_backend_revision') is not None
                    or manifest.get('ocr_revision') is not None):
                raise ValueError('invalid timeline variant')
            if article_text:
                from . import public_article

                if (not public_only or manifest['method'] != 'static_html_text'
                        or manifest['members'] != ['article.json']
                        or archive.namelist().count('article.json') != 1
                        or archive.getinfo('article.json').file_size > public_article.MAX_RESULT):
                    raise ValueError('invalid article bundle')
                article = json.loads(archive.read('article.json'))
                if (article['unverified_text'] is not True or type(article['truncated']) is not bool
                        or not isinstance(article['text'], str) or not 0 < len(article['text']) <= public_article.MAX_CHARS):
                    raise ValueError('invalid article text')
                return {'method': manifest['method'], 'text': article['text'], 'truncated': article['truncated']}
            if pdf_page is not None:
                from . import public_pdf

                if (not public_only or manifest['method'] != 'poppler_text_layer' or manifest['members'] != ['pdf.json']
                        or archive.namelist().count('pdf.json') != 1
                        or archive.getinfo('pdf.json').file_size > public_pdf.MAX_RESULT):
                    raise ValueError('invalid PDF bundle')
                pdf = json.loads(archive.read('pdf.json'))
                pages = pdf['pages']
                if (pdf['unverified_text'] is not True or not isinstance(pages, list)
                        or not 1 <= len(pages) <= public_pdf.PAGES or type(pdf_page) is not int
                        or not 1 <= pdf_page <= public_pdf.PAGES):
                    raise ValueError('invalid PDF excerpts')
                for index, entry in enumerate(pages, 1):
                    if (type(entry) is not dict or type(entry.get('page')) is not int or entry['page'] != index
                            or not isinstance(entry.get('text'), str) or len(entry['text']) > public_pdf.PAGE_CHARS
                            or type(entry.get('truncated')) is not bool):
                        raise ValueError('invalid PDF page')
                if pdf_page > len(pages):
                    return {'method': manifest['method'], 'sampled': False}
                selected = pages[pdf_page - 1]
                return {'method': manifest['method'], 'sampled': True, 'text': selected['text'],
                        'truncated': selected['truncated']}
        return {'receipt_id': receipt, 'sha256': digest, 'artifact': path, 'status': 'partial',
                'source_url': row[0], 'source_verified': manifest.get('source_verified') is True,
                'method': manifest['method']}
    except (OSError, ValueError, KeyError, TypeError, RecursionError, zipfile.BadZipFile) as exc:
        raise Blocked('extraction bundle unavailable') from exc
