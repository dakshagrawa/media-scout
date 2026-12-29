"""Authenticated native dashboard settings for the existing Scout policy."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time

from fastapi import APIRouter, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from hermes_cli import config as hermes_config
from hermes_cli.config_backend import CONFIG_MUTATION_LOCK
from hermes_cli.plugin_isolation import import_user_code


router = APIRouter()
DEFAULT = {'version': 1, 'focus_topics': [], 'context_scopes': [], 'review_mode': 'off', 'repo_issue_mode': 'off',
           'local_assessment_daily_limit': 0, 'public_source_lanes': []}
# The dashboard loads api files as standalone modules. Use the same policy source as
# the registered tool, without importing/re-registering the gateway plugin itself.
policy = import_user_code(Path(__file__).resolve().parents[1] / 'policy.py',
                          'hermes_media_scout_dashboard_policy')
if policy is None:
    raise ImportError('Media Scout policy is unavailable')


def _load_binding():
    module = import_user_code(Path(__file__).resolve().parents[1] / 'profile_binding.py',
                              'hermes_media_scout_dashboard_binding')
    if module is None:
        raise ImportError('Media Scout profile binding is unavailable')
    return module


binding = _load_binding()
_policy_snapshot = policy.snapshot
_assessment_reservations = policy.assessment_reservations
POLICY_KEYS = policy.POLICY_KEYS
ASSESSMENT_LIMIT_MAX = policy.MAX_LOCAL_ASSESSMENTS_PER_DAY
public_lane_selected = policy.public_lane_selected
intake_adapter_selected = policy.intake_adapter_selected
EXTRACTION_KEYS = {'local': 'allow_local_extraction', 'ocr': 'allow_local_ocr',
                   **policy.PUBLIC_LANE_SETTINGS}
DISCORD_IDS = ('owner_id', 'guild_id', 'parent_channel_id', 'intake_thread_id')
DISCORD_MODE = {'allow_discord_intake_commands': True, 'discord_commands_only': True}
TELEGRAM_IDS = ('telegram_owner_id', 'telegram_bot_id')
TELEGRAM_ENABLE = 'allow_telegram_intake'
PLATFORM_ID = re.compile(r'[1-9][0-9]{0,19}')


def _guard(request, *, writing=False):
    from hermes_cli.web_server import _require_token
    _require_token(request)
    if writing:
        origin = request.headers.get('origin')
        fetch_site = request.headers.get('sec-fetch-site')
        if (origin and origin != f'{request.url.scheme}://{request.url.netloc}') or (
                fetch_site and fetch_site not in ('same-origin', 'none')):
            raise HTTPException(403, 'Same-origin settings request required')
        if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json':
            raise HTTPException(415, 'JSON settings request required')


async def _body(request, keys):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 8192:
            raise HTTPException(413, 'Settings request too large')
        data.extend(chunk)
    try:
        body = json.loads(data)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, 'Invalid settings request') from exc
    if not isinstance(body, dict) or body.keys() != keys:
        raise HTTPException(422, 'Invalid settings request')
    return body


def _state(raw, *, error_code):
    active = raw is not None
    try:
        parsed = policy.snapshot(raw if active else DEFAULT)
    except ValueError as exc:
        raise HTTPException(error_code, 'Invalid Media Scout behavior policy') from exc
    # Distinguish a not-yet-configured profile from one explicitly using the safe defaults.
    revision = hashlib.sha256(f"{int(active)}:{parsed['revision']}".encode('ascii')).hexdigest()
    return {'active': active, 'revision': revision, 'instructions': parsed['instructions'],
            'policy': {key: parsed[key] for key in POLICY_KEYS if key in parsed},
            'local_assessment_limit_max': ASSESSMENT_LIMIT_MAX}


def _saved_settings():
    try:
        cfg = hermes_config.require_readable_config_before_write()
        entry = cfg.get('plugins', {}).get('entries', {}).get('media-scout', {})
        current = entry.get('settings', {})
        legacy = entry.get('config', {})
        if not isinstance(current, dict) or not isinstance(legacy, dict):
            raise ValueError('Malformed settings subtree')
        return {**legacy, **current}
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(409, 'Media Scout configuration is unreadable') from exc


def _read():
    return _state(_saved_settings().get('behavior_policy'), error_code=409)


def _versioned_settings(conflict):
    from hermes_cli.config_backend import supports_file_tooling
    from hermes_cli.config_store import ConfigStore

    if hermes_config.is_managed():
        raise HTTPException(403, 'This Media Scout setting is managed')
    if not supports_file_tooling():
        raise HTTPException(503, 'Media Scout settings require a local versioned config store')
    store = ConfigStore.active()
    version = store.cas_version()
    settings = _saved_settings()
    if version != store.cas_version():
        raise HTTPException(409, conflict)
    return store, version, settings


def _patch_setting(store, version, key, value, *, conflict, uncertain):
    from hermes_cli.config_backend import ConfigLockedError, ConfigVersionConflictError, ConfigWriteError

    try:
        store.patch_keys(set_keys={f'plugins.entries.media-scout.settings.{key}': value}, expected_version=version)
    except (PermissionError, ConfigLockedError) as exc:
        raise HTTPException(403, 'This Media Scout setting is managed') from exc
    except ConfigVersionConflictError as exc:
        raise HTTPException(409, conflict) from exc
    except (ConfigWriteError, OSError, ValueError) as exc:
        raise HTTPException(503, uncertain) from exc


def _binding_read():
    return binding.describe(_saved_settings().get(binding.SETTING), binding.home_identity())


def _intake_setup_snapshot(adapter):
    from hermes_constants import get_hermes_home

    home = binding.home_identity()
    version = None
    try:
        from hermes_cli.config_backend import supports_file_tooling
        from hermes_cli.config_store import ConfigStore
        store = ConfigStore.active()
        supported = supports_file_tooling() and callable(getattr(store, 'patch_keys', None)) and callable(
            getattr(store, 'cas_version', None))
    except ImportError:
        supported = False
    if not supported:
        status = 'unavailable'
    elif hermes_config.is_managed():
        status = 'managed'
    else:
        version = store.cas_version()
        settings = _saved_settings()
        if version != store.cas_version():
            raise HTTPException(409, 'Configuration changed; check intake setup again')
        if (not _state(settings.get('behavior_policy'), error_code=409)['active']
                or binding.state(settings.get(binding.SETTING), home) != 'connected'):
            status = 'needs_connection'
        elif (any(key in settings for key in (*DISCORD_IDS, *DISCORD_MODE, *TELEGRAM_IDS, TELEGRAM_ENABLE))
              or _scout_storage_present(get_hermes_home())):
            status = 'existing'
        elif not intake_adapter_selected(lambda: settings.get('behavior_policy'), adapter):
            status = 'paused'
        elif version is None:
            status = 'unavailable'
        else:
            status = 'ready'
    revision = hashlib.sha256(repr(('intake-setup-v1', adapter, home, status, version)).encode()).hexdigest()
    return dict(state=status, revision=revision), version


def _scout_storage_present(home):
    # Do not open a database or discover/search its contents to initialize an owner.
    parent = home / 'plugin-data'
    root = parent / 'media-scout'
    try:
        return (not stat.S_ISDIR(parent.lstat().st_mode) or not stat.S_ISDIR(root.lstat().st_mode)
                or next(root.iterdir(), None) is not None)
    except FileNotFoundError:
        return False
    except OSError:
        return True  # Not demonstrably empty.


def _save_intake_setup(adapter, expected, values):
    from hermes_cli.config_backend import ConfigLockedError, ConfigVersionConflictError, ConfigWriteError
    from hermes_cli.config_store import ConfigStore

    with CONFIG_MUTATION_LOCK:
        current, version = _intake_setup_snapshot(adapter)
        if current['state'] == 'managed':
            raise HTTPException(403, 'This Media Scout setup is managed')
        if current['revision'] != expected or current['state'] != 'ready':
            raise HTTPException(409, 'Intake setup changed or is not available; check again')
        try:
            ConfigStore.active().patch_keys(expected_version=version, set_keys={
                f'plugins.entries.media-scout.settings.{key}': value for key, value in values.items()})
        except ConfigLockedError as exc:
            raise HTTPException(403, 'An intake setting is managed; no setup applied') from exc
        except ConfigVersionConflictError as exc:
            raise HTTPException(409, 'Configuration changed; check intake setup again') from exc
        except (ConfigWriteError, OSError, ValueError) as exc:
            raise HTTPException(503, 'Intake setup could not be confirmed; check setup before retrying') from exc
        settings = _saved_settings()
        observed, _ = _intake_setup_snapshot(adapter)
        if observed['state'] != 'existing' or any(settings.get(key) != value for key, value in values.items()):
            raise HTTPException(409, 'Intake setup could not be confirmed; check setup before retrying')
        return observed


def _extraction_permissions(settings):
    home = binding.home_identity()
    connection = binding.describe(settings.get(binding.SETTING), home)
    state = _state(settings.get('behavior_policy'), error_code=409)
    permissions = {name: settings.get(key) is True for name, key in EXTRACTION_KEYS.items()}
    managed = hermes_config.is_managed()
    revision = hashlib.sha256(json.dumps([home, connection['revision'], state['revision'],
                                          managed, permissions], sort_keys=True).encode()).hexdigest()
    return dict(revision=revision, permissions=permissions,
                editable=state['active'] and connection['state'] == 'connected' and not managed)


def _write_extraction_permission(expected, capability, enabled):
    conflict = 'Extraction permissions changed; check them before saving'
    uncertain = 'Extraction permission could not be confirmed; check permissions'
    with CONFIG_MUTATION_LOCK:
        store, version, settings = _versioned_settings(conflict)
        current = _extraction_permissions(settings)
        if current['revision'] != expected:
            raise HTTPException(409, conflict)
        if not current['editable']:
            raise HTTPException(409, 'Connect this profile with a saved policy before editing permissions')
        if current['permissions'][capability] == enabled:
            return current
        key = EXTRACTION_KEYS[capability]
        _patch_setting(store, version, key, enabled, conflict=conflict, uncertain=uncertain)
        updated = _extraction_permissions(_saved_settings())
        if updated != _extraction_permissions({**settings, key: enabled}):
            raise HTTPException(409, uncertain)
        return updated


def _managed_creation_root():
    from hermes_constants import get_default_hermes_root, get_hermes_home, get_routing_process_hermes_home

    root = get_default_hermes_root().resolve()
    if (hermes_config.is_managed() or get_hermes_home().resolve() != root
            or get_routing_process_hermes_home().resolve() != root):
        return None
    return root


def _create_managed_profile(name):
    from hermes_cli.profiles import create_profile, profile_exists

    root = _managed_creation_root()
    if root is None:
        raise HTTPException(403, 'Open the root Hermes dashboard to create a profile')
    profiles = root / 'profiles'
    target = profiles / name
    # Native create can reclaim some deleted profile shells. This control never does.
    if profiles.is_symlink() or profiles.resolve() != profiles:
        raise HTTPException(409, 'Native profile directory could not be confirmed')
    if target.exists() or target.is_symlink():
        raise HTTPException(409, 'Profile name already exists; nothing was replaced')
    try:
        created = create_profile(name, clone_from=None, clone_config=False, clone_all=False,
                                 clone_channels=False, no_alias=True, seed_model=False)
    except FileExistsError as exc:
        raise HTTPException(409, 'Profile name already exists; nothing was replaced') from exc
    except ValueError as exc:
        raise HTTPException(422, 'Hermes does not allow that profile name') from exc
    except (OSError, RuntimeError) as exc:
        raise HTTPException(503, 'Profile creation could not be confirmed; check Hermes Profiles before retrying') from exc
    if created != target or not profile_exists(name) or target.is_symlink() or not target.is_dir():
        raise HTTPException(503, 'Profile creation could not be confirmed; check Hermes Profiles before retrying')
    return {'status': 'created', 'profile': name, 'scout': 'not_installed'}


def _binding_write(expected, enabled):
    conflict = 'Profile binding changed; reload before saving'
    uncertain = 'Profile binding could not be confirmed; reload'
    with CONFIG_MUTATION_LOCK:
        home = binding.home_identity()
        store, version, settings = _versioned_settings(conflict)
        observed = binding.describe(settings.get(binding.SETTING), home)
        if observed['revision'] != expected:
            raise HTTPException(409, conflict)
        if enabled and not _state(settings.get('behavior_policy'), error_code=409)['active']:
            raise HTTPException(409, 'Save a free-only behavior policy before connecting this profile')
        if observed['state'] == ('connected' if enabled else 'disconnected'):
            return observed
        record = binding.new(home, enabled)
        _patch_setting(store, version, binding.SETTING, record, conflict=conflict, uncertain=uncertain)
        if _saved_settings().get(binding.SETTING) != record or binding.home_identity() != home:
            raise HTTPException(409, uncertain)
        return binding.describe(record, home)


def _assessment_budget(settings):
    if settings.get('allow_local_assessment') is not True:
        return 'off', 'Local assessment is disabled.'
    from hermes_constants import get_hermes_home

    try:
        if not binding.active(settings.get):
            return 'off', 'Connect Media Scout to this profile before using local assessment.'
        active = _policy_snapshot(settings.get('behavior_policy'))
    except ValueError:
        return 'needs_configuration', 'Save a valid free-only behavior policy before using local assessment.'
    limit = active.get('local_assessment_daily_limit', ASSESSMENT_LIMIT_MAX)
    if limit == 0:
        return 'off', '0 new attempts allowed per rolling 24 hours; exact cached diagnostics may still replay.'
    if not active['focus_topics']:
        return 'needs_configuration', 'Save at least one focus topic before using local assessment.'
    stats_unavailable = ('attention', 'The rolling budget could not be read. No model or fallback was started.')
    owner = settings.get('owner_id')
    if not isinstance(owner, str) or not owner.strip():
        return 'needs_configuration', 'Configure an intake owner before using local assessment.'

    # Current profile only. Open an existing regular catalog, without bootstrapping
    # it or loading the assessment engine. Do not disclose paths, IDs or results.
    root = get_hermes_home() / 'plugin-data/media-scout'
    catalog = root / 'data.db'
    try:
        if any(path.is_symlink() for path in (root.parent, root, catalog)):
            return stats_unavailable
        try:
            mode = catalog.stat().st_mode
        except FileNotFoundError:
            used = 0
        else:
            if not stat.S_ISREG(mode):
                return stats_unavailable
            with closing(sqlite3.connect(catalog.absolute().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                db.execute('BEGIN')
                if db.execute("SELECT value FROM catalog_meta WHERE key='owner_id'").fetchone() != (owner,):
                    return stats_unavailable
                used = _assessment_reservations(db, int(time.time()))
        if (_saved_settings() != settings or get_hermes_home() / 'plugin-data/media-scout' != root):
            return stats_unavailable
    except (OSError, sqlite3.Error, HTTPException):
        return stats_unavailable
    remaining = max(0, limit - used)
    return ('configured' if remaining else 'attention',
            f'{used} of {limit} new attempts reserved in the last 24 hours; {remaining} remaining.')


def _setup_report(settings):
    # Report only fixed labels and remediation. Do not resolve operator paths,
    # inspect other profiles, read an account credential, or run a dependency.
    checks = []

    def add(label, status, next_step):
        checks.append(dict(label=label, status=status, next_step=next_step))

    def bounded_id(value):
        return isinstance(value, str) and 0 < len(value) <= 128 and bool(value.strip())

    owner = bounded_id(settings.get('owner_id'))
    discord = owner and all(bounded_id(settings.get(k)) for k in ('guild_id', 'parent_channel_id'))
    thread = settings.get('intake_thread_id', '')
    discord = discord and (thread == '' or bounded_id(thread))
    read_policy = lambda: settings.get('behavior_policy')
    if not intake_adapter_selected(read_policy, 'discord'):
        add('Discord intake', 'off', 'Paused by the saved messaging intake policy.')
    else:
        can_check = discord and bounded_id(thread) and settings.get('allow_discord_intake_commands') is True
        add('Discord intake', 'configured' if discord else 'needs_configuration',
            'Type /media-scout check in the configured thread to verify command admission.' if can_check else
            'To test command admission without writing a receipt, configure one exact thread and enable Scout commands.' if discord else
            'Set the Scout owner, guild, and intake parent; a thread restriction is optional.')
    sender, bot = (settings.get(k) for k in ('telegram_owner_id', 'telegram_bot_id'))
    if settings.get('allow_telegram_intake') is not True:
        add('Telegram intake', 'off', 'Enable only for an authorized threadless DM if needed.')
    elif not intake_adapter_selected(read_policy, 'telegram'):
        add('Telegram intake', 'off', 'Paused by the saved messaging intake policy.')
    else:
        telegram = owner and sender != bot and all(isinstance(v, str) and re.fullmatch(r'[1-9][0-9]{0,19}', v)
                                                  for v in (sender, bot))
        add('Telegram intake', 'configured' if telegram else 'needs_configuration',
            'Send /media_scout check in the configured bot DM to verify command admission.' if telegram else
            'Set the catalog owner and distinct numeric Telegram owner and receiving bot IDs.')

    def lane(label, key, tools, *, web=False, data=None, kind=None):
        if settings.get(key) is not True:
            add(label, 'off', 'This optional capability is not enabled.')
        elif kind and not public_lane_selected(lambda: settings.get('behavior_policy'), kind):
            add(label, 'off', 'Paused by the saved public extraction policy.')
        elif settings.get('allow_local_extraction') is not True or (web and settings.get('allow_web_links', True) is not True):
            add(label, 'needs_configuration', 'Enable local extraction and, for public URLs, permit web links.')
        else:
            try:
                missing = [name for name in tools if not ((path := Path('/usr/bin') / name).is_file()
                                                            and os.access(path, os.X_OK))]
                if data is not None and not data.is_file():
                    missing.append('English Tesseract data')
            except OSError:
                add(label, 'attention', 'Local dependency presence could not be checked.')
                return
            add(label, 'missing' if missing else 'configured',
                f"Provision the local dependency: {', '.join(missing)}." if missing else
                'Local files are present; sandbox startup and extraction were not tested.')

    lane('Offline video preview', 'allow_local_extraction', ('bwrap', 'ffmpeg', 'ffprobe'))
    lane('English OCR', 'allow_local_ocr', ('bwrap', 'tesseract'),
         data=Path('/usr/share/tesseract-ocr/5/tessdata/eng.traineddata'))
    lane('Public video', 'allow_public_video', ('bwrap', 'ffmpeg', 'ffprobe', 'curl', 'getent'), web=True, kind='video')
    lane('Public Mastodon media', 'allow_mastodon_social', ('bwrap', 'ffmpeg', 'ffprobe', 'curl', 'getent'), kind='social')
    lane('Public article text', 'allow_public_articles', ('curl', 'getent'), web=True, kind='article')
    lane('Public PDF text', 'allow_public_pdf', ('bwrap', 'pdftotext', 'curl', 'getent'), web=True, kind='pdf')
    lane('Public still images', 'allow_public_image', ('bwrap', 'ffmpeg', 'curl', 'getent'), web=True, kind='image')

    for label, path_key, enabled in (
        ('Local speech', 'local_stt_model_dir', settings.get('local_stt_model_dir') not in (None, '')),
        ('Local assessment', 'local_assessment_model', settings.get('allow_local_assessment') is True),
    ):
        path = settings.get(path_key)
        if not enabled:
            add(label, 'off', 'This optional local model is not enabled.')
        elif settings.get('allow_local_extraction') is not True and label == 'Local speech':
            add(label, 'needs_configuration', 'Enable local extraction before requesting offline speech.')
        elif not isinstance(path, str) or not path.startswith('/') or (label == 'Local assessment' and not path.endswith('.gguf')):
            add(label, 'needs_configuration', 'Set an absolute local model path for this capability.')
        else:
            add(label, 'configured', 'Model path is configured. Files, loadability and quality were not checked.')

    add('Local assessment budget', *_assessment_budget(settings))
    policy_set = settings.get('behavior_policy') is not None
    legacy_requested = not policy_set and settings.get('auto_review') is True
    add('Legacy review', 'attention' if legacy_requested else 'off',
        'Legacy auto-review is requested; this check neither dispatches nor verifies a free-only reviewer.' if legacy_requested
        else 'Not requested, or suppressed by the configured free-only policy. Reviewer execution is not tested.')
    return dict(version=1, scope='saved_profile_settings', checks=checks)


def _write(expected, draft):
    conflict = 'Settings changed; reload before saving'
    uncertain = 'Media Scout settings save could not be confirmed; reload'
    with CONFIG_MUTATION_LOCK:
        store, version, settings = _versioned_settings(conflict)
        if _state(settings.get('behavior_policy'), error_code=409)['revision'] != expected:
            raise HTTPException(409, conflict)
        _patch_setting(store, version, 'behavior_policy', draft['policy'], conflict=conflict, uncertain=uncertain)
        readback = _read()
        if readback != draft:
            raise HTTPException(409, uncertain)
        return readback


@router.get('/settings')
def current_settings(request: Request, response: Response):
    _guard(request)
    response.headers['Cache-Control'] = 'no-store'
    return _read()


@router.get('/preflight')
def preflight(request: Request, response: Response):
    _guard(request)
    response.headers['Cache-Control'] = 'no-store'
    return _setup_report(_saved_settings())


@router.get('/binding')
def current_binding(request: Request, response: Response):
    _guard(request)
    response.headers['Cache-Control'] = 'no-store'
    return _binding_read()


@router.get('/extraction-permissions')
def extraction_permissions(request: Request, response: Response):
    _guard(request)
    response.headers['Cache-Control'] = 'no-store'
    return _extraction_permissions(_saved_settings())


@router.get('/discord-setup')
def discord_setup(request: Request, response: Response):
    _guard(request)
    response.headers['Cache-Control'] = 'no-store'
    return _intake_setup_snapshot('discord')[0]


@router.put('/discord-setup')
async def save_discord_setup(request: Request, response: Response):
    return await _setup_intake(request, response, 'discord', DISCORD_IDS)


@router.get('/telegram-setup')
def telegram_setup(request: Request, response: Response):
    _guard(request)
    response.headers['Cache-Control'] = 'no-store'
    return _intake_setup_snapshot('telegram')[0]


@router.put('/telegram-setup')
async def save_telegram_setup(request: Request, response: Response):
    return await _setup_intake(request, response, 'telegram', TELEGRAM_IDS)


async def _setup_intake(request, response, adapter, identities):
    _guard(request, writing=True)
    body = await _body(request, {'expected_revision', 'confirm', *identities})
    scope = {key: body[key] for key in identities}
    expected = body['expected_revision']
    if (not isinstance(expected, str) or not binding.HEX.fullmatch(expected) or body['confirm'] is not True
            or not all(isinstance(value, str) and PLATFORM_ID.fullmatch(value) for value in scope.values())
            or len(set(scope.values())) != len(identities)):
        raise HTTPException(422, 'Provide distinct numeric IDs and confirm this scope')
    if adapter == 'discord':
        values = {**scope, **DISCORD_MODE}
    else:
        # A Telegram-only catalog owner must not alias any numeric Discord ID.
        values = {**scope, 'owner_id': f"telegram:{scope['telegram_owner_id']}", TELEGRAM_ENABLE: True}
    response.headers['Cache-Control'] = 'no-store'
    return await run_in_threadpool(_save_intake_setup, adapter, expected, values)


@router.put('/extraction-permissions')
async def save_extraction_permission(request: Request, response: Response):
    _guard(request, writing=True)
    body = await _body(request, {'expected_revision', 'capability', 'enabled'})
    expected, capability, enabled = body['expected_revision'], body['capability'], body['enabled']
    if (not isinstance(expected, str) or not binding.HEX.fullmatch(expected)
            or not isinstance(capability, str) or capability not in EXTRACTION_KEYS or type(enabled) is not bool):
        raise HTTPException(422, 'A current revision and supported extraction permission are required')
    response.headers['Cache-Control'] = 'no-store'
    return await run_in_threadpool(_write_extraction_permission, expected, capability, enabled)


@router.get('/managed-profile')
def managed_profile_capability(request: Request, response: Response):
    _guard(request)
    response.headers['Cache-Control'] = 'no-store'
    return {'can_create': _managed_creation_root() is not None}


@router.post('/managed-profile', status_code=201)
async def create_managed_profile(request: Request, response: Response):
    from hermes_constants import PROFILE_ID_RE

    _guard(request, writing=True)
    body = await _body(request, {'name', 'confirm'})
    name = body['name']
    if not isinstance(name, str) or not PROFILE_ID_RE.fullmatch(name) or name == 'default' or body['confirm'] is not True:
        raise HTTPException(422, 'A valid new profile name and explicit confirmation are required')
    response.headers['Cache-Control'] = 'no-store'
    return await run_in_threadpool(_create_managed_profile, name)


@router.put('/binding')
async def save_binding(request: Request, response: Response):
    _guard(request, writing=True)
    body = await _body(request, {'expected_revision', 'enabled'})
    expected, enabled = body['expected_revision'], body['enabled']
    if not isinstance(expected, str) or not binding.HEX.fullmatch(expected) or type(enabled) is not bool:
        raise HTTPException(422, 'A current revision and explicit connection choice are required')
    response.headers['Cache-Control'] = 'no-store'
    return await run_in_threadpool(_binding_write, expected, enabled)


@router.post('/settings/preview')
async def preview_settings(request: Request, response: Response):
    _guard(request, writing=True)
    body = await _body(request, {'policy'})
    if body['policy'] is None:
        raise HTTPException(422, 'A settings policy is required')
    response.headers['Cache-Control'] = 'no-store'
    return {'instructions': _state(body['policy'], error_code=422)['instructions']}


@router.put('/settings')
async def save_settings(request: Request, response: Response):
    _guard(request, writing=True)
    body = await _body(request, {'expected_revision', 'policy'})
    expected = body['expected_revision']
    if not isinstance(expected, str) or not re.fullmatch(r'[0-9a-f]{64}', expected) or body['policy'] is None:
        raise HTTPException(422, 'A settings policy and current revision are required')
    draft = _state(body['policy'], error_code=422)
    response.headers['Cache-Control'] = 'no-store'
    return await run_in_threadpool(_write, expected, draft)
