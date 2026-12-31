from contextlib import closing
import importlib
import json
import sys
from types import SimpleNamespace

import pytest

from test_media_scout_core import load_module


@pytest.mark.parametrize('case', ['sample', 'revoke_during_fetch', 'rate_limited', 'wrong_repo'])
def test_overlap_exact_scope_cache_and_revocation(monkeypatch, tmp_path, case):
    plugin = load_module(monkeypatch, tmp_path)
    values = dict(PLATFORM='discord', USER_ID='owner', ACTOR_ID='owner', SCOPE_ID='7', PARENT_CHAT_ID='8',
                  CHAT_ID='42', THREAD_ID='42', KEY='key')
    get = lambda name: values.get(name.removeprefix('HERMES_SESSION_'), '')
    monkeypatch.setitem(sys.modules, 'gateway.session_context', SimpleNamespace(
        bound_session_env=get, get_session_env=lambda name, default='': get(name) or default))
    settings: dict[str, object] = dict(owner_id='owner', guild_id='7', parent_channel_id='8',
                    behavior_policy=dict(version=1, context_scopes=['repositories']), public_overlap_repositories=['alice/example'])
    ctx = SimpleNamespace(get_config=settings.get)
    def call(action, **kwargs):
        return json.loads(plugin._handler(ctx, dict(action=action, **kwargs)))
    with closing(plugin._db()) as db:
        receipt = plugin.capture_receipt(db, '42', dict(platform='discord', user_id='owner', guild_id='7',
                    parent_chat_id='8', chat_id='42', thread_id='42', session_key='key'), 'https://example.org/guide.html')
        claim = plugin.claim(db, receipt['media_id'], 'owner')
        saved = plugin.save_evidence(db, receipt['media_id'], claim['claim_token'], 'Synthetic evidence',
                 dict(kind='text', audio=0, visual=0, pictures=0, times=[], has_media=False, text_segments=1,
                      text_content=['Only for the synthetic fixture.'], observations='Owner-reported media observation.'), 'complete')
    args = dict(receipt_id=receipt['receipt_id'], evidence_sha256=saved['evidence_hash'],
                policy_revision=call('policy_status')['revision'], repository='alice/example', query='Improve DNS notes')
    sent = []
    transport = importlib.import_module(f'{plugin.__name__}.public_video')

    def request(url, **options):
        sent.append(url)
        assert url == 'https://api.github.com/repos/alice/example/issues?state=open&sort=updated&per_page=12'
        assert options['limit'] <= 512 * 1024
        if case == 'revoke_during_fetch':
            settings['public_overlap_repositories'] = []
        if case == 'rate_limited':
            raise transport.Blocked('repo_overlap_rate_limited')
        if case == 'wrong_repo':
            return json.dumps([dict(number=7, title='Improve DNS notes', state='open',
                                    html_url='https://github.com/alice/unrelated/issues/7')]).encode()
        return json.dumps([dict(number=7, title='Improve DNS notes', state='open',
                         html_url='https://github.com/alice/example/issues/7', body='PRIVATE MARKER'),
                         dict(number=9, title='Improve DNS Notes', state='open',
                         html_url='https://github.com/alice/example/pull/9', pull_request={})]).encode()

    monkeypatch.setattr(transport, 'request', request)
    assert call('repo_overlap', **{**args, 'repository': 'alice/private'})['reason'] == 'repository_not_allowed'
    assert call('repo_overlap', **{**args, 'evidence_sha256': '0' * 64})['reason'] == 'evidence_revision_changed'
    values['ACTOR_ID'] = 'wrong'
    assert call('repo_overlap', **args)['status'] == 'blocked'
    values['ACTOR_ID'] = 'owner'
    assert not sent

    def propose(title):
        return call('triage', **{k: args[k] for k in ('receipt_id', 'evidence_sha256', 'policy_revision')},
                    assessment=dict(relevance='relevant', overlap='unknown', requested_outcomes=['repo_improvement'],
                   context_target=dict(scope='repositories', query='alice/example', proposed_title=title)))

    without_sample = propose(args['query'])
    assert [x['kind'] for x in without_sample['outcomes']] == ['check_context'] and not sent
    result = call('repo_overlap', **args)
    if case != 'sample':
        reason = {'revoke_during_fetch': 'repository_lookup_revoked', 'rate_limited': 'repo_overlap_rate_limited',
                  'wrong_repo': 'invalid_public_repository_sample'}[case]
        assert result == dict(status='blocked', reason=reason)
        settings['public_overlap_repositories'] = ['alice/example']
        assert call('repo_overlap', **args)['status'] == 'blocked' and len(sent) == 1
        return
    assert result['status'] == 'possible_overlap' and result['matches'] == [
       dict(kind='issue', number=7, url='https://github.com/alice/example/issues/7'),
       dict(kind='pull_request', number=9, url='https://github.com/alice/example/pull/9')]
    assert not result['cached'] and 'PRIVATE MARKER' not in json.dumps(result)
    candidate = propose(args['query'])
    assert [x['kind'] for x in candidate['outcomes']] == ['check_existing_item']
    assert candidate['context']['matches'] == result['matches'] and not candidate['executed']
    assert propose('  ')['status'] == 'blocked'
    assert propose(args['query'].upper())['decision_id'] == candidate['decision_id']
    miss = call('repo_overlap', **{**args, 'query': 'Unrelated new title'})
    assert miss['status'] == 'no_exact_match_in_sample' and miss['cached'] and len(sent) == 1
    draft = propose('Unrelated new title')
    assert [x['kind'] for x in draft['outcomes']] == ['repo_improvement']
    assert draft['context']['publication_authorized'] is False
    assert draft['context']['coverage'] == 'first_page_exact_title_only'
    content = dict(title='Unrelated new title', problem='The DNS examples omit reserved names.',
                   change='Add an example using a reserved name.', acceptance='Verify the rendered example uses .invalid.')
    def write(proposal, fields=content):
        return call('repo_draft_save', decision_id=proposal['decision_id'], issue_draft=fields)

    def read(proposal):
        return call('repo_draft_get', decision_id=proposal['decision_id'])

    assert write(candidate)['status'] == 'blocked'
    assert write(draft, dict(content, publish=True))['reason'] == 'invalid_private_repository_draft'
    assert write(draft, dict(content, title='Different title'))['reason'] == 'repository_draft_title_mismatch'
    overlap_module = importlib.import_module(f'{plugin.__name__}.repo_overlap')
    before_check = overlap_module.cached_context

    def revoke_at_check(*params, **options):
        checked = before_check(*params, **options)
        settings['public_overlap_repositories'] = []
        return checked

    with monkeypatch.context() as scoped:
        scoped.setattr(overlap_module, 'cached_context', revoke_at_check)
        assert write(draft)['reason'] == 'repository_draft_sample_or_authority_changed'
    settings['public_overlap_repositories'] = ['alice/example']
    recorded = write(draft)
    assert recorded['status'] == 'private_draft_saved' and not recorded['publication_authorized']
    assert 'issue_draft' not in recorded and recorded['reused'] is False
    assert write(draft) == {**recorded, 'reused': True}
    assert write(draft, dict(content, change='Different change'))['reason'] == 'different_repository_draft_already_saved'
    fetched = read(draft)
    assert fetched['issue_draft'] == content and fetched['draft_id'] == recorded['draft_id']
    assert fetched['repository'] == 'alice/example' and not fetched['publication_authorized']
    assert fetched['duplicate_clearance'] is False
    values['ACTOR_ID'] = 'wrong'
    assert read(draft)['status'] == 'blocked' and write(draft)['status'] == 'blocked'
    values['ACTOR_ID'] = 'owner'
    assert len(sent) == 1
    original_policy = settings['behavior_policy']
    for mode, review, expected in (('off', 'off', 'no_action'), ('draft', 'off', 'repo_improvement'),
                                  ('ask', 'off', 'ask_owner'), ('review', 'off', 'defer'),
                                  ('review', 'candidate', 'repository_review_candidate')):
        settings['behavior_policy'] = dict(version=1, context_scopes=['repositories'],
                                          review_mode=review, repo_issue_mode=mode)
        active = call('policy_status')
        assert active.get('repo_issue_mode') == mode
        before_args = dict(args)
        args['policy_revision'] = active['revision']
        try:
            candidate = propose('Fresh local-only title')
            assert [x['kind'] for x in candidate['outcomes']] == [expected]
            assert not candidate['executed'] and len(sent) == 1
            if mode == 'off':
                assert 'context' not in candidate
                assert call('repo_overlap', **args)['reason'] == 'repository_issue_mode_off'
            else:
                assert candidate['context']['publication_authorized'] is False
            if mode == 'ask':
                class Source(SimpleNamespace):
                    def to_dict(self):
                        return dict(platform='discord', user_id=self.user_id, scope_id=self.scope_id,
                                    parent_chat_id=self.parent_chat_id)

                monkeypatch.setitem(sys.modules, 'gateway.session', SimpleNamespace(SessionSource=Source))
                source = Source(platform=SimpleNamespace(value='discord'), user_id='owner', scope_id='7',
                                parent_chat_id='8', chat_id='42', thread_id='42', is_bot=False)
                prompts = []

                def respond(question, choices):
                    prompts.append((question, choices))
                    assert 'Fresh local-only title' not in question
                    return 'keep-private'

                ctx.ask_choice = respond
                text = f"decide-repo {candidate['decision_id']}"
                def command(suffix='', channel='key'):
                    return json.loads(plugin._command(ctx, text + suffix, source=source, session_key=channel))

                assert command(channel='wrong')['status'] == 'blocked' and not prompts
                reply = command()
                assert reply['status'] == 'choice_suggested' and reply['recorded'] is False and len(prompts) == 1
                with closing(plugin._db()) as db:
                    assert not any('owner_choice_recorded' in row[0] for row in db.execute('SELECT result FROM scout_decisions'))
                values['ACTOR_ID'] = 'wrong'
                assert command(' keep-private')['status'] == 'blocked'
                values['ACTOR_ID'] = 'owner'
                confirmed = command(' keep-private')
                assert confirmed['status'] == 'owner_choice_recorded' and not confirmed['publication_authorized']
                assert confirmed['choice'] == 'keep-private' and not confirmed['reused']
                assert command() == {**confirmed, 'reused': True} and len(prompts) == 1
                assert command(' dismiss')['reason'] == 'different_repository_choice_already_recorded'
                kept = write(candidate, dict(content, title='Fresh local-only title'))
                assert kept['status'] == 'private_draft_saved' and not kept['publication_authorized']
                settled = propose('Fresh local-only title')
                assert settled['decision_id'] == candidate['decision_id'] and settled['reused']
                assert [x['kind'] for x in settled['outcomes']] == ['repo_improvement']
                assert settled['owner_choice']['choice_id'] == confirmed['choice_id']
                assert settled['owner_choice']['publication_authorized'] is False
                # A different authorized sample snapshot with the same miss does not ask again.
                with closing(plugin._db()) as db:
                    db.execute('UPDATE scout_repo_samples SET started=started-1,expires=expires-1')
                    db.commit()
                refreshed = propose('Fresh local-only title')
                assert refreshed['decision_id'] != settled['decision_id']
                assert refreshed['owner_choice']['choice_id'] == confirmed['choice_id'] and len(prompts) == 1
                other = propose('Different private candidate')
                assert [x['kind'] for x in other['outcomes']] == ['ask_owner'] and 'owner_choice' not in other
                dismissed = json.loads(plugin._command(ctx, f"decide-repo {other['decision_id']} dismiss",
                                                       source=source, session_key='key'))
                assert dismissed['choice'] == 'dismiss' and not dismissed['publication_authorized']
                assert propose('Different private candidate')['outcomes'] == [dict(kind='no_action', state='not_executed',
                            reason='owner_dismissed_repository_candidate')]
                assert write(other, dict(content, title='Different private candidate'))['status'] == 'blocked'
                with closing(plugin._db()) as db:
                    db.execute('UPDATE scout_repo_samples SET started=started+1,expires=expires+1')
                    db.commit()
        finally:
            args.update(before_args)
    settings['behavior_policy'] = original_policy
    overlap = importlib.import_module(f'{plugin.__name__}.repo_overlap')
    real_lookup = overlap.cached_context

    def revoke_after_read(*args, **kwargs):
        checked = real_lookup(*args, **kwargs)
        settings['public_overlap_repositories'] = []
        return checked

    with monkeypatch.context() as scoped:
        scoped.setattr(overlap, 'cached_context', revoke_after_read)
        assert propose(args['query']) == dict(status='blocked', reason='context_changed_before_save')
    assert call('repo_overlap', **args)['reason'] == 'repository_not_allowed' and len(sent) == 1
    assert read(draft)['status'] == 'blocked'
    assert [x['kind'] for x in propose(args['query'])['outcomes']] == ['check_context']
    settings['public_overlap_repositories'] = ['alice/example']
    monkeypatch.setattr(overlap, 'time', SimpleNamespace(time=lambda: result['observed_at'] + overlap.TTL))
    assert read(draft)['reason'] == 'repository_draft_sample_or_authority_changed'
    expired = propose(args['query'])
    assert expired['context']['status'] == 'stale'
    assert [x['kind'] for x in expired['outcomes']] == ['check_context']
    with closing(plugin._db()) as db:
        records = db.execute('SELECT result FROM scout_decisions').fetchall()
        assert len(records) == 14 and all(not any(title in row[0] for title in
            (args['query'], 'Unrelated new title', 'Fresh local-only title', 'Different private candidate')) for row in records)
    settings['behavior_policy'] = dict(version=1, context_scopes=[])
    for target in (dict(scope='repositories', query='alice/example'),
                   dict(scope='repositories', query='alice/example', proposed_title=args['query'])):
        forbidden = call('triage', receipt_id=args['receipt_id'], evidence_sha256=args['evidence_sha256'],
                         policy_revision=call('policy_status')['revision'],
                         assessment=dict(relevance='relevant', overlap='unknown', requested_outcomes=['repo_improvement'],
                                         context_target=target))
        assert forbidden['context']['status'] == 'forbidden'
        assert [x['kind'] for x in forbidden['outcomes']] == ['check_context']
    assert len(sent) == 1
