from contextlib import closing
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest


def module():
    path = Path(__file__).resolve().parents[2] / 'plugins/media-scout/learning.py'
    spec = importlib.util.spec_from_file_location('scout_learning', path)
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


def test_retain_and_search_provenance():
    learning = module()
    db = sqlite3.connect(':memory:')
    learning.init(db)
    fields = dict(owner='alice', receipt_id='a'*32, decision_id='b'*64,
                  evidence_sha256='c'*64, source_url='https://example.org/source',
                  statement='A source-linked statement')
    result = learning.retain(db, **fields)
    assert result['reused'] is False
    assert len(result['reference_id']) == 64
    canonical = json.dumps(fields, sort_keys=True, ensure_ascii=True, separators=(',', ':'))
    assert result['reference_id'] == hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    cards = learning.search(db, owner='alice', query='source-linked')['results']
    assert len(cards) == 1
    assert cards[0] == {**fields, 'reference_id': result['reference_id'], 'revision': 1,
                        'classification': 'attributed_unverified'}
    db.close()


@pytest.fixture
def store():
    learning = module()
    db = sqlite3.connect(':memory:')
    learning.init(db)
    yield learning, db
    db.close()


def fields(**changes):
    value = dict(owner='alice', receipt_id='a'*32, decision_id='b'*64,
                 evidence_sha256='c'*64, source_url='https://example.org/a',
                 statement='literal 100%_match')
    value.update(changes)
    return value


def test_duplicate_owner_forget_and_literal(store):
    learning, db = store
    ref = learning.retain(db, **fields())
    assert learning.retain(db, **fields()) == {**ref, 'reused': True}
    assert learning.search(db, owner='alice', query='%_')['results'][0]['reference_id'] == ref['reference_id']
    assert learning.search(db, owner='alice', query='%x')['results'] == []
    assert learning.search(db, owner='bob', query='literal') == {'results': []}
    assert learning.forget(db, owner='bob', reference_id=ref['reference_id']) == {'status': 'not_found'}
    assert learning.forget(db, owner='alice', reference_id=ref['reference_id']) == {'status': 'forgotten'}
    assert learning.forget(db, owner='alice', reference_id=ref['reference_id']) == {'status': 'not_found'}


def test_get_reference_is_exact_and_owner_scoped(store):
    learning, db = store
    retained = learning.retain(db, **fields())
    ref = retained['reference_id']
    expected = {**fields(), 'reference_id': ref, 'revision': 1, 'classification': 'attributed_unverified'}
    assert learning.get(db, owner='alice', reference_id=ref) == {'status': 'found', 'reference': expected}
    assert learning.get(db, owner='bob', reference_id=ref) == {'status': 'not_found'}
    with pytest.raises(ValueError, match='reference_id'):
        learning.get(db, owner='alice', reference_id=ref[:63])
    learning.forget(db, owner='alice', reference_id=ref)
    assert learning.get(db, owner='alice', reference_id=ref) == {'status': 'not_found'}


def test_missing_table_and_transactions():
    learning = module()
    db = sqlite3.connect(':memory:')
    try:
        assert learning.search(db, owner='alice', query='x') == {'results': []}
        assert learning.forget(db, owner='alice', reference_id='a'*64) == {'status': 'not_found'}
        assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []
        db.execute('BEGIN')
        learning.init(db)
        assert db.in_transaction
        learning.retain(db, **fields())
        db.rollback()
        assert learning.search(db, owner='alice', query='literal') == {'results': []}
        learning.init(db)
        db.execute('BEGIN')
        ref = learning.retain(db, **fields())['reference_id']
        db.commit()
        db.execute('BEGIN')
        learning.forget(db, owner='alice', reference_id=ref)
        db.rollback()
        assert len(learning.search(db, owner='alice', query='literal')['results']) == 1
    finally:
        db.close()


def test_separate_connection_reopen(tmp_path):
    learning = module()
    path = tmp_path / 'references.sqlite'
    writer = sqlite3.connect(path)
    try:
        learning.init(writer)
        ref = learning.retain(writer, **fields())['reference_id']
        writer.commit()
    finally:
        writer.close()
    reader = sqlite3.connect(path)
    try:
        card = learning.search(reader, owner='alice', query='literal')['results'][0]
        assert card == {**fields(), 'reference_id': ref, 'revision': 1,
                        'classification': 'attributed_unverified'}
    finally:
        reader.close()


@pytest.mark.parametrize('change', [
    {'owner': ''}, {'owner': 'x'*129}, {'owner': 'a\nb'},
    {'receipt_id': 'A'*32}, {'receipt_id': 'a'*31}, {'receipt_id': 'g'*32},
    {'decision_id': 'b'*63}, {'decision_id': 'B'*64},
    {'evidence_sha256': 'c'*65}, {'evidence_sha256': None},
    {'source_url': 'http://example.org'}, {'source_url': 'https://u:p@example.org'},
    {'source_url': 'https:///path'}, {'source_url': 'https://example.org:99999'},
    {'source_url': 'https://example.org/' + 'x'*2048},
    {'source_url': 'https://example.org/a b'},
    {'statement': ''}, {'statement': '    '}, {'statement': 'x'*1001}, {'statement': 'line\nbreak'},
])
def test_invalid_retain(store, change):
    learning, db = store
    with pytest.raises(ValueError):
        learning.retain(db, **fields(**change))
    assert learning.search(db, owner='alice', query='literal') == {'results': []}


@pytest.mark.parametrize('query', ['', '   ', 'x'*129, 'bad\nquery', None])
def test_invalid_query(store, query):
    learning, db = store
    with pytest.raises(ValueError):
        learning.search(db, owner='alice', query=query)


def test_bound_and_order(store):
    learning, db = store
    refs = [learning.retain(db, **fields(statement=f'entry {i}'))['reference_id']
            for i in range(256)]
    with pytest.raises(ValueError):
        learning.retain(db, **fields(statement='entry overflow'))
    assert learning.retain(db, **fields(statement='entry 0'))['reused']
    assert not learning.retain(db, **fields(owner='bob', statement='entry other'))['reused']
    cards = learning.search(db, owner='alice', query='entry')['results']
    assert [c['reference_id'] for c in cards] == sorted(refs)[:10]


def test_correct_revision_preserves_id_provenance_and_prevents_duplicate_retention(store):
    learning, db = store
    original = fields()
    ref = learning.retain(db, **original)['reference_id']
    replacement = 'Corrected creator claim'
    assert learning.correct(db, owner='bob', reference_id=ref, revision=1,
                            statement=replacement) == {'status': 'not_found'}
    result = learning.correct(db, owner='alice', reference_id=ref, revision=1, statement=replacement)
    assert result == {'status': 'corrected', 'reference_id': ref, 'revision': 2, 'reused': False}
    assert learning.correct(db, owner='alice', reference_id=ref, revision=1,
                            statement=replacement) == {**result, 'reused': True}
    assert learning.correct(db, owner='alice', reference_id=ref, revision=1,
                            statement='Stale alternative') == {'status': 'conflict', 'reason': 'reference_revision_changed'}
    assert learning.retain(db, **original)['reference_id'] == ref
    assert learning.retain(db, **{**original, 'statement': replacement})['reference_id'] == ref
    assert learning.search(db, owner='alice', query='literal')['results'] == []
    assert learning.search(db, owner='alice', query='creator claim')['results'] == [
        {**original, 'statement': replacement, 'reference_id': ref, 'revision': 2,
         'classification': 'attributed_unverified'}]
    assert learning.forget(db, owner='alice', reference_id=ref) == {'status': 'forgotten'}
    assert not learning.search(db, owner='alice', query='creator claim')['results']


def test_legacy_reference_reads_without_write_and_can_upgrade_transactionally():
    learning = module()
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('''CREATE TABLE media_scout_references (reference_id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                   receipt_id TEXT NOT NULL, decision_id TEXT NOT NULL, evidence_sha256 TEXT NOT NULL,
                   source_url TEXT NOT NULL, statement TEXT NOT NULL)''')
        ref = 'd' * 64
        db.execute('INSERT INTO media_scout_references VALUES (?,?,?,?,?,?,?)', (ref, *fields().values()))
        db.commit()
        assert learning.search(db, owner='alice', query='literal')['results'][0]['revision'] == 1
        assert len(db.execute('PRAGMA table_info(media_scout_references)').fetchall()) == 7
        db.execute('BEGIN IMMEDIATE')
        assert learning.correct(db, owner='alice', reference_id=ref, revision=1, statement='Updated')['revision'] == 2
        db.rollback()
        assert len(db.execute('PRAGMA table_info(media_scout_references)').fetchall()) == 7
        assert learning.search(db, owner='alice', query='literal')['results'][0]['reference_id'] == ref
