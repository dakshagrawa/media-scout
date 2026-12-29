"""Exact, allowlisted reads from the active Hermes profile's registries."""
import os
import re
import stat

from .context_inventory import valid_query

NAME = re.compile(r'[A-Za-z][A-Za-z0-9_-]{0,63}')
SCOPES = {'tools', 'skills'}
VERSION_LIMIT = 8192
VERSION = re.compile(r'[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}(?:-(?:alpha|beta|rc)\.?[0-9]{1,6})?')


def _identifier(scope, value):
    if not isinstance(value, str) or len(value) > 128:
        return False
    parts = value.split(':') if scope == 'skills' else [value]
    return (len(parts) == (2 if scope == 'skills' else 1)
            and all(NAME.fullmatch(part) and valid_query(scope, part) for part in parts))


def _snapshot(raw):
    if raw is None:
        return {}
    if (not isinstance(raw, dict) or not raw.keys() <= (SCOPES | {'skill_versions'})
            or any(not isinstance(names, list) or len(names) > 32
                   or not all(_identifier('skills' if scope == 'skill_versions' else scope, name) for name in names)
                   or len(set(names)) != len(names) for scope, names in raw.items())):
        raise ValueError('invalid native lookup allowlist')
    if not set(raw.get('skill_versions', ())) <= set(raw.get('skills', ())):
        raise ValueError('skill version lookup requires exact registration allowlist')
    return {scope: tuple(names) for scope, names in raw.items()}


def _declared_version(path):
    """Project one version from the bounded frontmatter of the exact registry path."""
    try:
        if path.name != 'SKILL.md' or not path.is_absolute() or path.resolve(strict=True) != path:
            return None
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb', buffering=0) as file:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                return None
            prefix = file.read(VERSION_LIMIT)
            after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            return None
        lines = re.match(rb'\A(?:\xef\xbb\xbf)?---\r?\n(.*?)\r?\n---[ \t]*\r?\n', prefix, re.S)
        if not lines:
            return None
        from hermes_yaml import safe_load
        metadata = safe_load(lines[1].decode('utf-8'))
    except Exception:
        # The registration itself is still known. Do not print untrusted YAML or errors.
        return None
    version = metadata.get('version') if isinstance(metadata, dict) else None
    return version if isinstance(version, str) and len(version) <= 40 and VERSION.fullmatch(version) else None


def lookup(scope, query, read_allowlist, authorized, home):
    """Return None for an unconfigured target, allowing the separate supplied snapshot."""
    if scope not in SCOPES:
        return None
    base = dict(provenance='native_registration', scope=scope)
    try:
        allowed = _snapshot(read_allowlist())
        if not _identifier(scope, query) or query not in allowed.get(scope, ()):
            return None
        if not authorized():
            return dict(status='forbidden', **base)
        from hermes_cli.plugins import get_plugin_manager
        from hermes_constants import hermes_home_key

        manager = get_plugin_manager()  # do not discover/load additional plugins
        if manager.scope_key != hermes_home_key(home):
            return dict(status='unavailable', **base)
        entry = dict(scope=scope, id=query, label=query, registration='registered_not_permission_checked')
        if scope == 'skills':
            path = manager.find_plugin_skill(query)
            present = path is not None
            if present and query in allowed.get('skill_versions', ()):
                if not authorized() or allowed != _snapshot(read_allowlist()):
                    return dict(status='forbidden', **base)
                version = _declared_version(path)
                if version is None:
                    entry['version_status'] = 'unavailable'
                else:
                    entry['version'] = version
                if manager.find_plugin_skill(query) != path:
                    return dict(status='unavailable', **base)
        else:
            from tools.registry import registry
            present = registry.get_entry(query, scope=manager.scope_key) is not None
        if not authorized() or allowed != _snapshot(read_allowlist()):
            return dict(status='forbidden', **base)
    except (AttributeError, ImportError, OSError, RuntimeError, TypeError, ValueError):
        return dict(status='unavailable', **base)
    if not present:
        return dict(status='not_found', freshness='on_request', **base)
    return dict(status='found', freshness='on_request', **base, entry=entry)
