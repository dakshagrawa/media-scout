"""Exercise the real Scout handler and proposal ledger around a bounded model seam."""
from contextlib import closing
import importlib
import json
import sys
from types import SimpleNamespace

import pytest

from test_media_scout_core import load_module


@pytest.mark.parametrize('finish,content,expected', [
    ('length', 'partial private text', {'error': 'incomplete_completion'}),
    ('stop', None, {'error': 'invalid_output'}),
    ('stop', '{}', {'content': '{}'}),
])
def test_runner_returns_only_allowed_failure_metadata(monkeypatch, tmp_path, finish, content, expected):
    plugin = load_module(monkeypatch, tmp_path)
    runner = importlib.import_module(f'{plugin.__name__}.local_assessment_runner')
    usage = dict(prompt_tokens=300, completion_tokens=25)
    monkeypatch.setattr(runner, 'request', lambda *a, **k: dict(choices=[dict(
        finish_reason=finish, message=dict(content=content))], usage={**usage, 'other': 'not exposed'}))
    assert runner.completion(b'{}') == {**expected, 'usage': usage}

    def timeout(*args, **kwargs):
        raise TimeoutError('private runtime detail')

    monkeypatch.setattr(runner, 'request', timeout)
    assert runner.completion(b'{}') == {'error': 'completion_timeout'}


def test_larger_local_weights_require_memory_headroom(monkeypatch, tmp_path):
    plugin = load_module(monkeypatch, tmp_path)
    module = importlib.import_module(f'{plugin.__name__}.local_assessment')
    runtime = tmp_path / 'runtime-fixture'
    runtime.touch()
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'bwrap').touch()
    monkeypatch.setattr(module.local_preview, 'BIN', bin_dir)
    monkeypatch.setattr(module, 'SERVER', runtime)
    monkeypatch.setattr(module, '_cpu', lambda: runtime)
    model = tmp_path.resolve() / 'fixture.gguf'

    def resize(size):
        with model.open('wb') as file:
            file.write(b'GGUF')
            file.truncate(size)  # Logical size only; no actual model is installed by this test.

    resize(1_834_426_016)
    assert module.model_revision(str(model))
    resize(2 * 1024**3 + 1)
    assert module.model_revision(str(model)) is None
    resize(1_834_426_016)
    meminfo = tmp_path / 'meminfo'
    monkeypatch.setattr(module, 'MEMINFO', meminfo)
    calls = []

    def isolated(*args, **kwargs):
        calls.append(True)
        return b'{}'

    monkeypatch.setattr(module.local_preview, '_run_isolated', isolated)
    meminfo.write_text('MemAvailable: 2500000 kB\n')
    with pytest.raises(module.local_preview.Blocked, match='local_assessment_resource_limit'):
        module.generate(str(model), {})
    assert not calls
    meminfo.write_text('MemAvailable: 4500000 kB\n')
    assert module.generate(str(model), {}) == {} and calls == [True]
    meminfo.unlink()
    with pytest.raises(module.local_preview.Blocked, match='local_assessment_resource_limit'):
        module.generate(str(model), {})
    assert calls == [True]


def test_model_uses_short_enum_without_reserving_tokens_for_prose(monkeypatch, tmp_path):
    plugin = load_module(monkeypatch, tmp_path)
    module = importlib.import_module(f'{plugin.__name__}.local_assessment')
    weights = tmp_path / 'weights.gguf'
    weights.write_bytes(b'GGUF fixture')
    meminfo = tmp_path / 'meminfo'
    meminfo.write_text('MemAvailable: 4500000 kB\n')
    monkeypatch.setattr(module, 'MEMINFO', meminfo)

    def isolated(_argv, snapshot, *_args, **_kwargs):
        snapshot.seek(0)
        request = json.load(snapshot)
        assert request['max_tokens'] <= 32
        schema = request['response_format']['json_schema']['schema']
        assert schema['required'] == ['relevance']
        assert set(schema['properties']) == {'relevance'}
        assert 'not enough evidence' in request['messages'][0]['content']
        return b'{"content":"{\\"relevance\\":\\"unknown\\"}","usage":{"prompt_tokens":220,"completion_tokens":7}}'

    monkeypatch.setattr(module.local_preview, '_run_isolated', isolated)
    raw = module.generate(str(weights), {'evidence': 'Part of a sentence.', 'focus_topics': ['Astronomy']})
    result = module._output(raw)
    assert result == dict(state='assessed', assessment=dict(relevance='unknown', credibility='uncertain',
                         reason='Local classifier could not determine relevance.'),
                         usage=dict(prompt_tokens=220, completion_tokens=7))


@pytest.mark.parametrize('case', ['reference', 'injected', 'invalid_json', 'incomplete', 'timed_out', 'resource_limit',
                                  'revoked', 'local_only', 'summary_only', 'daily_budget',
                                  'budget_changes_preserve_replay', 'intake_paused', 'intake_paused_in_flight'])
def test_native_action_uses_exact_evidence_once_and_cannot_dispatch(monkeypatch, tmp_path, case):
    plugin = load_module(monkeypatch, tmp_path)
    scope = dict(PLATFORM='discord', USER_ID='owner', ACTOR_ID='owner', SCOPE_ID='7', PARENT_CHAT_ID='8',
                 CHAT_ID='42', THREAD_ID='42', KEY='key')
    lookup = lambda name: scope.get(name.removeprefix('HERMES_SESSION_'), '')
    monkeypatch.setitem(sys.modules, 'gateway.session_context', SimpleNamespace(
        bound_session_env=lookup, get_session_env=lambda name, default='': lookup(name) or default))
    settings = dict(owner_id='owner', guild_id='7', parent_channel_id='8', allow_local_assessment=True,
                    local_assessment_model='/only/operator.gguf', behavior_policy=dict(version=1,
                        review_mode='candidate', focus_topics=['DNS infrastructure']))
    paused = dict(version=1, review_mode='candidate', focus_topics=['DNS infrastructure'], intake_adapters=[])
    ctx = SimpleNamespace(get_config=settings.get)
    with closing(plugin._db()) as db:
        receipt = plugin.capture_receipt(db, 'first-pass', dict(platform='discord', user_id='owner', guild_id='7',
                  parent_chat_id='8', chat_id='42', thread_id='42', session_key='key'),
                  'https://example.org/notes.html', {'local_only': 'keep this local',
                                                    'summary_only': 'summary only'}.get(case, ''))
        media = receipt['media_id']
        claim = plugin.claim(db, media, 'owner')
        saved = plugin.save_evidence(db, media, claim['claim_token'], 'Reserved test domains',
                    dict(kind='text', audio=0, visual=0, pictures=0, times=[], has_media=False, text_segments=1,
                         text_content=['.invalid is reserved for clearly invalid names.'],
                         observations='Use reserved names in examples.'), 'complete')
    def call(action, **kwargs):
        return json.loads(plugin._handler(ctx, dict(action=action, **kwargs)))
    args = dict(receipt_id=receipt['receipt_id'], evidence_sha256=saved['evidence_hash'],
                policy_revision=call('policy_status')['revision'])
    assert call('assess_local', **dict(args, evidence_sha256='0' * 64)).get('reason') == 'evidence_revision_changed'
    module = importlib.import_module(f'{plugin.__name__}.local_assessment')
    monkeypatch.setattr(module, 'model_revision', lambda path: 'qualified-model')
    invoked = []
    decision = dict(relevance='relevant')

    def generate(path, packet):
        assert path == '/only/operator.gguf'
        assert '.invalid is reserved' in packet['evidence'] and packet['focus_topics'] == ['DNS infrastructure']
        invoked.append(True)
        usage = {'prompt_tokens': 234, 'completion_tokens': 46}
        if case == 'invalid_json':
            return {'content': '{', 'usage': usage}
        if case == 'incomplete':
            return {'error': 'incomplete_completion', 'usage': usage}
        if case == 'timed_out':
            return {'error': 'completion_timeout'}
        if case == 'resource_limit':
            raise module.local_preview.Blocked('local_assessment_resource_limit')
        if case == 'injected':
            return {'content': json.dumps({**decision, 'publish_issue': True}), 'usage': {}}
        if case == 'revoked':
            settings['allow_local_assessment'] = False
        if case == 'intake_paused_in_flight':
            settings['behavior_policy'] = paused
        return {'content': json.dumps(decision), 'usage': {'prompt_tokens': 234, 'completion_tokens': 46}}

    monkeypatch.setattr(module, 'generate', generate)
    if case == 'daily_budget':
        settings['behavior_policy'] = dict(version=1, review_mode='candidate', focus_topics=['DNS infrastructure'],
                                           local_assessment_daily_limit=0)
        effective = call('policy_status')
        assert effective.get('local_assessment_daily_limit') == 0
        args['policy_revision'] = effective['revision']
    # Origin and enable gates must be checked before any model call.
    scope['THREAD_ID'] = 'wrong'
    assert call('assess_local', **args)['status'] == 'blocked' and not invoked
    scope['THREAD_ID'] = '42'
    if case == 'intake_paused':
        settings['behavior_policy'] = paused
        from_policy = importlib.import_module(f'{plugin.__name__}.policy')
        args['policy_revision'] = from_policy.snapshot(settings['behavior_policy'])['revision']
    if case in {'intake_paused', 'intake_paused_in_flight'}:
        out = call('assess_local', **args)
        assert out == {'status': 'blocked', 'reason': ('intake_adapter_paused' if case == 'intake_paused'
                                                       else 'local_assessment_revoked')}
        assert len(invoked) == (0 if case == 'intake_paused' else 1)
        with closing(plugin._db()) as db:
            if case == 'intake_paused':
                assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='scout_assessments'").fetchone()
            else:
                assert db.execute('SELECT result FROM scout_assessments').fetchall() == [(None,)]
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='scout_decisions'").fetchone()
        return
    out = call('assess_local', **args)
    if case == 'reference':
        assert out['status'] == 'recorded' and out['executed'] is False
        assert out['outcomes'] == [dict(kind='defer', state='candidate', reason='local_classifier_unqualified')]
        assert out['assessment_origin'] == 'local_classifier_unqualified'
        manual = call('triage', **args, assessment=dict(relevance='relevant', overlap='unknown',
                      requested_outcomes=['reference']))
        assert [entry['kind'] for entry in manual['outcomes']] == ['reference']
        assert manual['decision_id'] != out['decision_id']
        assert out['local_assessment']['assessment'] == dict(relevance='relevant', credibility='uncertain',
                                                              reason='Local classifier marked the evidence on-topic.')
        assert out['local_assessment']['usage'] == {'prompt_tokens': 234, 'completion_tokens': 46}
        replay = call('assess_local', **args)
        assert replay['decision_id'] == out['decision_id'] and replay['local_assessment']['reused']
    elif case == 'injected':
        assert out['status'] == 'recorded' and out['outcomes'][0]['kind'] == 'defer'
        assert out['local_assessment']['state'] == 'invalid_output'
        assert call('assess_local', **args)['local_assessment']['reused']
    elif case in {'invalid_json', 'incomplete', 'timed_out', 'resource_limit'}:
        state = {'invalid_json': 'invalid_output', 'incomplete': 'incomplete_completion',
                 'timed_out': 'completion_timeout', 'resource_limit': 'local_assessment_resource_limit'}[case]
        usage = ({'prompt_tokens': 234, 'completion_tokens': 46} if case in {'invalid_json', 'incomplete'}
                 else {'prompt_tokens': None, 'completion_tokens': None})
        assert [entry['kind'] for entry in out['outcomes']] == ['defer'] and not out['executed']
        outcome = out['local_assessment']
        assert (outcome['state'], outcome['assessment'], outcome['usage']) == (state, None, usage)
        replay = call('assess_local', **args)
        assert replay['decision_id'] == out['decision_id']
        assert replay['local_assessment'] == {**outcome, 'reused': True}
    elif case == 'revoked':
        assert out['status'] == 'blocked' and out['reason'] == 'local_assessment_revoked'
        settings['allow_local_assessment'] = True
        assert call('assess_local', **args)['status'] == 'blocked'
    elif case == 'daily_budget':
        assert out == {'status': 'blocked', 'reason': 'local_assessment_daily_limit'}
    elif case == 'budget_changes_preserve_replay':
        result = out['local_assessment']
        assert not result['reused']
        settings['behavior_policy'] = dict(version=1, review_mode='candidate', focus_topics=['DNS infrastructure'],
                                          local_assessment_daily_limit=1)
        effective = call('policy_status')
        assert effective.get('local_assessment_daily_limit') == 1
        assert call('assess_local', **args)['reason'] == 'policy_revision_changed'
        args['policy_revision'] = effective['revision']
        replay = call('assess_local', **args)['local_assessment']
        assert replay == {**result, 'reused': True}
        with closing(plugin._db()) as db:
            second = plugin.capture_receipt(db, 'second-pass', dict(platform='discord', user_id='owner', guild_id='7',
                      parent_chat_id='8', chat_id='43', thread_id='43', session_key='second-key'),
                      'https://example.org/other-notes.html')
            second_media = second['media_id']
            second_claim = plugin.claim(db, second_media, 'owner')
            second_saved = plugin.save_evidence(db, second_media, second_claim['claim_token'], 'Reserved test domains',
                        dict(kind='text', audio=0, visual=0, pictures=0, times=[], has_media=False, text_segments=1,
                             text_content=['.invalid is reserved for clearly invalid names.'],
                             observations='Use reserved names in examples.'), 'complete')
        second_args = dict(args, receipt_id=second['receipt_id'], evidence_sha256=second_saved['evidence_hash'])
        scope.update(CHAT_ID='43', THREAD_ID='43', KEY='second-key')
        assert call('assess_local', **second_args)['reason'] == 'local_assessment_daily_limit'
        with closing(plugin._db()) as db:
            [(started,)] = db.execute('SELECT started FROM scout_assessments').fetchall()
        clock = SimpleNamespace(time=lambda: started + 86399)
        monkeypatch.setattr(module, 'time', clock)
        assert call('assess_local', **second_args)['reason'] == 'local_assessment_daily_limit'
        clock.time = lambda: started + 86400
        assert not call('assess_local', **second_args)['local_assessment']['reused']
        with closing(plugin._db()) as db:
            assert db.execute('SELECT count(*) FROM scout_assessments').fetchone() == (2,)
    else:
        assert [entry['kind'] for entry in out['outcomes']] == ['local_only']
    assert len(invoked) == (0 if case in {'local_only', 'summary_only', 'daily_budget'}
                            else 2 if case == 'budget_changes_preserve_replay' else 1)
    with closing(plugin._db()) as db:
        assert not db.execute('SELECT 1 FROM reviews').fetchall()
        if case == 'reference':
            raw = db.execute('SELECT result FROM scout_decisions WHERE id=?', (out['decision_id'],)).fetchone()[0]
            saved = json.loads(raw)
            assert saved['assessment_origin'] == 'local_classifier_unqualified' and saved['outcomes'] == out['outcomes']
