import importlib
import importlib.util
from pathlib import Path
import unittest

MODULE = Path(__file__).resolve().parents[2] / 'plugins/media-scout/context_inventory.py'


def load():
    spec = importlib.util.spec_from_file_location('context_inventory', MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ContextInventoryTests(unittest.TestCase):
    def test_found_projects_only_approved_fields(self):
        snapshot = {'version': 1, 'owner_id': 'owner', 'captured_at': 100000,
                    'entries': [{'scope': 'skills', 'id': 'Example', 'label': 'Example Skill',
                                 'aliases': ['alias'], 'version': '1.0', 'description': 'private'}]}
        self.assertEqual(load().lookup(snapshot, owner_id='owner', enabled_scopes=['skills'],
                                      scope='skills', query='ALIAS', now=100000), {
            'status': 'found', 'entry': {'scope': 'skills', 'id': 'Example',
                                         'label': 'Example Skill', 'aliases': ['alias'],
                                         'version': '1.0'}})

    def test_statuses_and_boundaries(self):
        lookup = load().lookup
        snapshot = {'version': 1, 'owner_id': 'owner', 'captured_at': 100000, 'entries': []}
        def call(s=snapshot, **kw):
            args = {'owner_id': 'owner', 'enabled_scopes': ['skills'], 'scope': 'skills',
                    'query': 'missing', 'now': 100000}
            args.update(kw)
            return lookup(s, **args)['status']
        self.assertEqual(call(), 'not_found')
        self.assertEqual(call(None), 'unavailable')
        self.assertEqual(call(owner_id='other'), 'forbidden')
        self.assertEqual(call(enabled_scopes=[]), 'forbidden')
        self.assertEqual(call(scope='tools'), 'forbidden')
        self.assertEqual(call(now=186400), 'not_found')
        self.assertEqual(call(now=186401), 'stale')
        self.assertEqual(call(now=99999), 'unavailable')
        self.assertEqual(call(dict(snapshot, version=True)), 'unavailable')
        self.assertEqual(call(dict(snapshot, entries=[{'scope': []}])), 'unavailable')
        self.assertEqual(call(dict(snapshot, entries=[{}] * 1001)), 'unavailable')

    def test_exact_matching_deduplication_and_ambiguity(self):
        lookup = load().lookup
        first = {'scope': 'skills', 'id': 'Alpha', 'label': 'First', 'aliases': ['Shared']}
        second = {'scope': 'skills', 'id': 'Beta', 'label': 'Second', 'aliases': ['shared']}
        snapshot = {'version': 1, 'owner_id': 'owner', 'captured_at': 1,
                    'entries': [first, first.copy(), second]}
        def call(query):
            return lookup(snapshot, owner_id='owner', enabled_scopes=['skills'],
                          scope='skills', query=query, now=1)
        self.assertEqual(call('alpha')['status'], 'found')
        self.assertEqual(call('First')['status'], 'found')
        self.assertEqual(call('alp')['status'], 'not_found')
        self.assertEqual(call('SHARED'), {'status': 'ambiguous'})

    def test_unsafe_exposed_values_fail_closed(self):
        lookup = load().lookup
        entry = {'scope': 'skills', 'id': 'safe', 'label': 'Safe', 'aliases': []}
        for key, value in [('id', 'https://example.com'), ('label', 'password'),
                           ('aliases', ['sk-abcdefghijklmnop']), ('version', 'x' * 129)]:
            with self.subTest(key=key):
                bad = dict(entry, **{key: value})
                snapshot = {'version': 1, 'owner_id': 'owner', 'captured_at': 1, 'entries': [bad]}
                self.assertEqual(lookup(snapshot, owner_id='owner', enabled_scopes=['skills'],
                                        scope='skills', query='safe', now=1),
                                 {'status': 'unavailable'})

    def test_repository_exact_identity_and_rename(self):
        lookup = load().lookup
        entry = {'scope': 'repositories', 'id': 'owner/new-repo', 'label': 'New Repo',
                 'aliases': ['owner/old-repo']}
        snapshot = {'version': 1, 'owner_id': 'owner', 'captured_at': 1, 'entries': [entry]}
        def call(query):
            return lookup(snapshot, owner_id='owner', enabled_scopes=['repositories'],
                          scope='repositories', query=query, now=1)
        self.assertEqual(call('OWNER/OLD-REPO')['entry']['id'], 'owner/new-repo')
        self.assertEqual(call('../new-repo')['status'], 'unavailable')


def test_native_allowlist_fails_closed_before_authorization_or_registry(monkeypatch, tmp_path):
    from test_media_scout_core import load_module

    plugin = load_module(monkeypatch, tmp_path)
    live = importlib.import_module(f'{plugin.__name__}.native_context')

    def no_access():
        raise AssertionError('an unlisted or malformed lookup must not touch authorization or registry')

    assert live.lookup('skills', 'scout:other', lambda: {'skills': ['scout:workflow']}, no_access, tmp_path) is None
    for invalid in ({'skills': ['scout:../other']}, {'tools': ['github' + '_pat_fake_value']},
                    {'skills': ['scout:workflow'] * 2}, {'repositories': ['owner/repo']}, {'tools': ['a'] * 33},
                    {'skills': ['scout:workflow'], 'skill_versions': ['scout:unlisted']}):
        assert live.lookup('skills', 'scout:workflow', lambda: invalid, no_access, tmp_path) == {
            'status': 'unavailable', 'provenance': 'native_registration', 'scope': 'skills'}


def test_native_skill_version_reads_only_exact_opted_in_registration(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace
    import yaml
    from test_media_scout_core import load_module

    plugin = load_module(monkeypatch, tmp_path)
    live = importlib.import_module(f'{plugin.__name__}.native_context')
    name = 'scout:workflow'
    skill = tmp_path / 'SKILL.md'
    metadata = b'---\ndescription: Never return this metadata\nversion: "1.2.3"\n---\n'
    skill.write_bytes(metadata + b'Private skill body\n' * 500)
    calls = []

    def find(query):
        assert query == name
        calls.append(query)
        return skill

    scope = str(tmp_path)
    manager = SimpleNamespace(scope_key=scope, find_plugin_skill=find)
    monkeypatch.setitem(sys.modules, 'hermes_cli.plugins', SimpleNamespace(get_plugin_manager=lambda: manager))
    monkeypatch.setitem(sys.modules, 'hermes_constants', SimpleNamespace(hermes_home_key=str))
    monkeypatch.setitem(sys.modules, 'hermes_yaml', SimpleNamespace(safe_load=yaml.safe_load))
    allowed = {'skills': [name]}
    assert 'version' not in live.lookup('skills', name, lambda: allowed, lambda: True, tmp_path)['entry']
    allowed['skill_versions'] = [name]
    found = live.lookup('skills', name, lambda: allowed, lambda: True, tmp_path)
    assert found['entry']['version'] == '1.2.3'
    assert 'Private' not in repr(found) and 'metadata' not in repr(found)
    for contents in (b'---\nversion: 1.2.3-token-not-a-version\n---\n',
                     b'---\nversion: 1.2.3\n' + b'x' * 8192 + b'\n---\n',
                     b'---\nname: workflow\n---\nversion: 9.9.9\n'):
        skill.write_bytes(contents)
        result = live.lookup('skills', name, lambda: allowed, lambda: True, tmp_path)
        assert result['status'] == 'found' and result['entry']['version_status'] == 'unavailable'
        assert 'version' not in result['entry']
    old = skill.rename(tmp_path / 'other.md')
    old.write_bytes(metadata)
    skill.symlink_to(old)
    result = live.lookup('skills', name, lambda: allowed, lambda: True, tmp_path)
    assert result['entry']['version_status'] == 'unavailable'
    previous = len(calls)
    assert live.lookup('skills', name, lambda: allowed, lambda: False, tmp_path)['status'] == 'forbidden'
    assert len(calls) == previous


if __name__ == '__main__':
    unittest.main()
