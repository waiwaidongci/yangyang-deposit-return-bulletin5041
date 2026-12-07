"""Admission, quarantine, and stable historical index snapshots."""
import json

from ..codec import encode
from ..errors import ServiceError
from . import revisions, semantics

MAX_SNAPSHOT = 1800


def configure(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS source_record(
            revision TEXT NOT NULL REFERENCES index_revision(name),
            id TEXT NOT NULL,
            payload TEXT NOT NULL,
            sighting_revision TEXT NOT NULL REFERENCES index_revision(name),
            PRIMARY KEY(revision,id)
        ) WITHOUT ROWID
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS source_quarantine(
            revision TEXT NOT NULL REFERENCES index_revision(name),
            ordinal INTEGER NOT NULL,
            identifier TEXT,
            reason TEXT NOT NULL,
            PRIMARY KEY(revision,ordinal)
        ) WITHOUT ROWID
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS source_change(
            revision TEXT NOT NULL REFERENCES index_revision(name),
            id TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('insert','amend','withdraw')),
            PRIMARY KEY(revision,id)
        ) WITHOUT ROWID
    ''')


def record_id(value):
    return revisions.key(value, 'record id')


def put(db, revision, identifier, row):
    previous = db.execute('SELECT payload FROM source_record WHERE revision=? AND id=?',
                          (revision, identifier)).fetchone()
    payload = encode(row)
    if previous and previous['payload'] == payload:
        raise ValueError('unchanged_record')
    db.execute('''
        INSERT INTO source_record VALUES(?,?,?,?)
        ON CONFLICT(revision,id) DO UPDATE SET payload=excluded.payload,
        sighting_revision=excluded.sighting_revision
    ''', (revision, identifier, payload, revision))
    return 'amend' if previous else 'insert'


def apply(db, revision, parent, entries):
    if parent is not None:
        db.execute('''
            INSERT INTO source_record(revision,id,payload,sighting_revision)
            SELECT ?,id,payload,sighting_revision FROM source_record WHERE revision=?
        ''', (revision, parent))
    accepted = rejected = 0
    seen = set()
    for ordinal, entry in enumerate(entries, 1):
        identifier = None
        try:
            if not isinstance(entry, dict):
                raise ValueError('record_not_object')
            identifier = record_id(entry.get('id'))
            if identifier in seen:
                raise ValueError('duplicate_id')
            seen.add(identifier)
            operation = entry.get('op', 'upsert')
            if operation == 'withdraw':
                if set(entry) != {'id', 'op'}:
                    raise ValueError('withdrawal_has_record_fields')
                deleted = db.execute('DELETE FROM source_record WHERE revision=? AND id=?', (revision, identifier))
                if not deleted.rowcount:
                    raise ValueError('withdrawal_target_unknown')
                change = 'withdraw'
            elif operation == 'upsert':
                change = put(db, revision, identifier, semantics.clean_record(entry))
            else:
                raise ValueError('unknown_change_operation')
        except ValueError as exc:
            rejected += 1
            db.execute('INSERT INTO source_quarantine VALUES(?,?,?,?)', (revision, ordinal, identifier, str(exc)))
        else:
            db.execute('INSERT INTO source_change VALUES(?,?,?)', (revision, identifier, change))
            accepted += 1
    count = db.execute('SELECT count(*) FROM source_record WHERE revision=?', (revision,)).fetchone()[0]
    if count > MAX_SNAPSHOT:
        raise ServiceError(422, 'edition_capacity', 'Partition the source before publishing this edition')
    return accepted, rejected


def stage(db, data):
    return revisions.register(db, data, apply)


def load(db, rev):
    if rev is None:
        return []
    selected = db.execute('SELECT id,payload,sighting_revision FROM source_record WHERE revision=? ORDER BY id', (rev,))
    return [dict(json.loads(row['payload']), id=row['id'], source_revision=row['sighting_revision']) for row in selected]


def page_filters(data, default=20):
    limit = data.get('limit', default)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be from 1 to 100')
    after = data.get('after')
    if after is not None:
        record_id(after)
    return limit, after or ''


def browse(db, data):
    rev = revisions.key(data.get('revision'))
    revisions.get(db, rev)
    limit, after = page_filters(data)
    cursor = db.execute('''
        SELECT id,payload,sighting_revision FROM source_record WHERE revision=? AND id>?
        ORDER BY id LIMIT ?
    ''', (rev, after, limit + 1)).fetchall()
    selected = [dict(json.loads(row['payload']), id=row['id'], source_revision=row['sighting_revision'])
                for row in cursor[:limit]]
    return {'revision': rev, 'records': selected, 'next_after': selected[-1]['id'] if len(cursor) > limit else None}


def quarantine(db, data):
    rev = revisions.key(data.get('revision'))
    revisions.get(db, rev)
    start = data.get('after_ordinal', 0)
    limit = data.get('limit', 25)
    if type(start) is not int or not 0 <= start <= 300:
        raise ValueError('after_ordinal must be from 0 to 300')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be from 1 to 100')
    rows = db.execute('''
        SELECT ordinal,identifier,reason FROM source_quarantine WHERE revision=? AND ordinal>?
        ORDER BY ordinal LIMIT ?
    ''', (rev, start, limit + 1)).fetchall()
    return {'revision': rev, 'quarantined': [dict(row) for row in rows[:limit]],
            'next_after_ordinal': rows[limit - 1]['ordinal'] if len(rows) > limit else None}


def changes(db, data):
    rev = revisions.key(data.get('revision'))
    revisions.get(db, rev)
    limit, after = page_filters(data)
    rows = db.execute('''
        SELECT id,operation FROM source_change WHERE revision=? AND id>? ORDER BY id LIMIT ?
    ''', (rev, after, limit + 1)).fetchall()
    return {'revision': rev, 'changes': [dict(row) for row in rows[:limit]],
            'next_after': rows[limit - 1]['id'] if len(rows) > limit else None}
