"""Build immutable index editions and switch the active pointer by compare-and-swap."""
import re

from ..codec import payload_hash
from ..errors import ServiceError

KEY = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")


def key(value, label='revision'):
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ValueError(f'{label} must be a lower-case identifier')
    return value


def configure(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS index_revision(
            name TEXT PRIMARY KEY,
            parent TEXT REFERENCES index_revision(name),
            digest TEXT NOT NULL,
            source TEXT NOT NULL,
            accepted INTEGER NOT NULL CHECK(accepted >= 0),
            rejected INTEGER NOT NULL CHECK(rejected >= 0),
            prepared_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS index_pointer(
            slot INTEGER PRIMARY KEY CHECK(slot=1),
            name TEXT REFERENCES index_revision(name),
            epoch INTEGER NOT NULL CHECK(epoch >= 0)
        )
    ''')
    db.execute('INSERT OR IGNORE INTO index_pointer VALUES(1,NULL,0)')
    db.execute('''
        CREATE TABLE IF NOT EXISTS index_switch(
            epoch INTEGER PRIMARY KEY,
            previous TEXT REFERENCES index_revision(name),
            current TEXT NOT NULL REFERENCES index_revision(name),
            reason TEXT NOT NULL,
            switched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    ''')


def get(db, name):
    row = db.execute('SELECT * FROM index_revision WHERE name=?', (name,)).fetchone()
    if row is None:
        raise ServiceError(404, 'edition_unknown', f'No index edition {name}')
    return dict(row)


def current(db):
    row = db.execute('SELECT name,epoch FROM index_pointer WHERE slot=1').fetchone()
    return {'revision': row['name'], 'epoch': row['epoch']}


def register(db, data, apply):
    name = key(data.get('revision'))
    parent = data.get('parent')
    if parent is not None:
        key(parent, 'parent')
        get(db, parent)
    source = data.get('source')
    if not isinstance(source, str) or not 1 <= len(source.strip()) <= 120:
        raise ValueError('source must identify the upstream issue or file')
    source = source.strip()
    entries = data.get('entries')
    if not isinstance(entries, list) or not 1 <= len(entries) <= 300:
        raise ValueError('entries must contain 1–300 changes')
    digest = payload_hash({'parent': parent, 'source': source, 'entries': entries})
    former = db.execute('SELECT * FROM index_revision WHERE name=?', (name,)).fetchone()
    if former:
        if former['digest'] != digest:
            raise ServiceError(409, 'edition_changed', 'Edition identity already binds different input')
        return format_receipt(former)
    db.execute('INSERT INTO index_revision(name,parent,digest,source,accepted,rejected) VALUES(?,?,?,?,0,0)',
               (name, parent, digest, source))
    accepted, rejected = apply(db, name, parent, entries)
    db.execute('UPDATE index_revision SET accepted=?,rejected=? WHERE name=?', (accepted, rejected, name))
    return format_receipt(get(db, name))


def format_receipt(row):
    fields = ('name', 'parent', 'source', 'accepted', 'rejected', 'digest')
    return {field: row[field] for field in fields}


def set_live(db, data, restore=False):
    name = key(data.get('revision'))
    edition = get(db, name)
    epoch = data.get('expected_epoch')
    if type(epoch) is not int or epoch < 0:
        raise ValueError('expected_epoch must be a nonnegative integer')
    live = current(db)
    if live['epoch'] != epoch:
        raise ServiceError(409, 'epoch_changed', 'Refresh the active edition before switching it')
    if name == live['revision']:
        return dict(live, changed=False)
    if edition['accepted'] == 0:
        raise ServiceError(409, 'no_usable_changes', 'Quarantined index changes cannot become live')
    if restore:
        if not db.execute('SELECT 1 FROM index_switch WHERE current=?', (name,)).fetchone():
            raise ServiceError(409, 'not_previously_live', 'Restore requires an edition previously served')
    elif edition['parent'] != live['revision']:
        raise ServiceError(409, 'edition_fork', 'Prepare against the active edition or explicitly restore')
    reason = data.get('reason', 'upstream issue received' if not restore else None)
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 160:
        raise ValueError('reason must contain up to 160 characters')
    next_epoch = epoch + 1
    pointer = db.execute('UPDATE index_pointer SET name=?,epoch=? WHERE slot=1 AND epoch=?',
                         (name, next_epoch, epoch))
    if pointer.rowcount != 1:
        raise ServiceError(409, 'epoch_changed', 'Active edition changed while switching')
    db.execute('INSERT INTO index_switch(epoch,previous,current,reason) VALUES(?,?,?,?)',
               (next_epoch, live['revision'], name, reason.strip()))
    return {'revision': name, 'epoch': next_epoch, 'changed': True}


def history(db, data):
    before = data.get('before_epoch', 2**63 - 1)
    limit = data.get('limit', 20)
    if type(before) is not int or not 1 <= before <= 2**63 - 1:
        raise ValueError('before_epoch is outside the supported range')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be from 1 to 100')
    changes = db.execute('SELECT * FROM index_switch WHERE epoch < ? ORDER BY epoch DESC LIMIT ?',
                         (before, limit + 1)).fetchall()
    next_page = changes[limit - 1]['epoch'] if len(changes) > limit else None
    return dict(current(db), switches=[dict(row) for row in changes[:limit]], next_before_epoch=next_page)


def lineage(db, data):
    name = key(data.get('revision'))
    chain = []
    while name is not None and len(chain) < 64:
        row = get(db, name)
        chain.append(format_receipt(row))
        name = row['parent']
    return {'ancestors': chain, 'next_revision': name}
