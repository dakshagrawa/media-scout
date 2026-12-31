"""Logical Scout binding to the native effective Hermes home; no profile mutation."""
import hashlib
import json
import os
import re
import secrets


SETTING = 'profile_binding'
HEX = re.compile(r'[0-9a-f]{64}')


def home_identity():
    from hermes_constants import get_hermes_home

    return hashlib.sha256(b'media-scout-home-v1\0' + os.fsencode(get_hermes_home().resolve())).hexdigest()


def state(raw, home):
    if raw is None:
        return 'legacy'
    if (not isinstance(raw, dict) or raw.keys() != {'version', 'home', 'enabled', 'generation'}
            or type(raw['version']) is not int or raw['version'] != 1 or type(raw['enabled']) is not bool
            or not all(isinstance(raw[k], str) and HEX.fullmatch(raw[k]) for k in ('home', 'generation'))):
        return 'invalid'
    if raw['home'] != home:
        return 'different_profile'
    return 'connected' if raw['enabled'] else 'disconnected'


def active(read):
    try:
        raw = read(SETTING, None)
        return raw is None or state(raw, home_identity()) == 'connected'
    except (AttributeError, ImportError, OSError, RuntimeError, ValueError, TypeError):
        return False


def describe(raw, home):
    from hermes_cli.profiles import get_active_profile_name

    mode = state(raw, home)
    # Invalid data is neither echoed nor used as a serialization input.
    generation = raw['generation'] if mode in ('connected', 'disconnected', 'different_profile') else None
    revision = hashlib.sha256(json.dumps([home, mode, generation], separators=(',', ':')).encode('ascii')).hexdigest()
    return {'profile': get_active_profile_name(), 'state': mode, 'revision': revision}


def new(home, enabled):
    return {'version': 1, 'home': home, 'enabled': enabled, 'generation': secrets.token_hex(32)}
