"""Validate previously issued search handoffs against current evidence."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import notices, records, revisions, semantics


def configure(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS search_handoff(
            token TEXT PRIMARY KEY,
            revision TEXT NOT NULL REFERENCES index_revision(name),
            epoch INTEGER NOT NULL,
            notice_epoch INTEGER NOT NULL,
            request TEXT NOT NULL,
            response TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            issued_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS handoff_check(
            sequence INTEGER PRIMARY KEY,
            token TEXT NOT NULL REFERENCES search_handoff(token),
            checked_epoch INTEGER NOT NULL,
            checked_notice_epoch INTEGER NOT NULL,
            outcome TEXT NOT NULL,
            checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    db.execute('CREATE INDEX IF NOT EXISTS handoff_checks_by_token ON handoff_check(token,sequence)')


def run(db, data):
    when = notices.day(data.get('day'))
    limit = data.get('limit', 8)
    if type(limit) is not int or not 1 <= limit <= 30:
        raise ValueError('limit must be from 1 to 30')
    state = revisions.current(db)
    notice_epoch = notices.current(db)
    candidates, context = semantics.select(records.load(db, state['revision']), data)
    active = notices.for_day(db, when, notice_epoch)
    visible, suppressed = notices.apply(candidates, active)
    search_context = dict(data, _context=context)
    outcome = semantics.outcome(visible, search_context)
    if state['revision'] is None:
        outcome = 'index_unavailable'
    elif not visible and candidates:
        outcome = 'held_by_notice'
    elif suppressed and outcome == semantics.READY and semantics.outcome(candidates, search_context) != semantics.READY:
        outcome = 'under_editorial_review'
    return dict(state, notice_epoch=notice_epoch, outcome=outcome, day=when,
                matches=visible[:limit], match_ids=[row['id'] for row in visible[:limit]],
                match_count=len(visible), suppressed=suppressed[:limit], context=context)


def signature(result):
    keys = ('day', 'outcome', 'matches', 'match_count', 'suppressed', 'context')
    return payload_hash({field: result[field] for field in keys})


def issue(db, data):
    output = run(db, data)
    if not output['matches'] or output['revision'] is None or output['outcome'] != semantics.READY:
        raise ServiceError(409, 'review_required', 'Confirm the result before issuing a handoff')
    fingerprint = signature(output)
    identity = {key: output[key] for key in ('epoch', 'notice_epoch', 'revision')}
    token = payload_hash({'request': data, 'result': fingerprint, **identity})
    db.execute('''
        INSERT OR IGNORE INTO search_handoff(token,revision,epoch,notice_epoch,request,response,fingerprint)
        VALUES(?,?,?,?,?,?,?)
    ''', (token, output['revision'], output['epoch'], output['notice_epoch'], encode(data), encode(output), fingerprint))
    return dict(output, handoff=token)


def load(db, data):
    token = data.get('handoff')
    if not isinstance(token, str) or len(token) != 64 or any(x not in '0123456789abcdef' for x in token):
        raise ValueError('handoff must be a previously issued identifier')
    row = db.execute('SELECT * FROM search_handoff WHERE token=?', (token,)).fetchone()
    if row is None:
        raise ServiceError(404, 'handoff_unknown', 'Handoff was not found')
    return row


def recheck(db, data):
    row = load(db, data)
    now = run(db, json.loads(row['request']))
    if signature(now) != row['fingerprint']:
        outcome = 'evidence_changed'
    elif (now['epoch'], now['notice_epoch']) != (row['epoch'], row['notice_epoch']):
        outcome = 'revalidated'
    else:
        outcome = 'current'
    db.execute('''
        INSERT INTO handoff_check(token,checked_epoch,checked_notice_epoch,outcome) VALUES(?,?,?,?)
    ''', (row['token'], now['epoch'], now['notice_epoch'], outcome))
    before = json.loads(row['response'])
    return {'handoff': row['token'], 'status': outcome, 'issued_revision': row['revision'],
            'current_revision': now['revision'], 'issued_match_ids': before['match_ids'],
            'current_match_ids': now['match_ids'], 'current_outcome': now['outcome'],
            'match_changes': response_delta(before, now)}


def details(db, data):
    row = load(db, data)
    before = data.get('before', 2**63 - 1)
    limit = data.get('limit', 15)
    if type(before) is not int or not 1 <= before <= 2**63 - 1:
        raise ValueError('before must be a positive sequence')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be from 1 to 100')
    checks = db.execute('''
        SELECT sequence,checked_epoch,checked_notice_epoch,outcome,checked_at FROM handoff_check
        WHERE token=? AND sequence<? ORDER BY sequence DESC LIMIT ?
    ''', (row['token'], before, limit + 1)).fetchall()
    return {'issued': json.loads(row['response']), 'issued_at': row['issued_at'],
            'checks': [dict(item) for item in checks[:limit]],
            'next_before': checks[limit - 1]['sequence'] if len(checks) > limit else None}


def recently_issued(db, data):
    rev = data.get('revision')
    if rev is not None:
        revisions.get(db, revisions.key(rev))
    limit = data.get('limit', 20)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be from 1 to 100')
    rows = db.execute('''
        SELECT token,revision,epoch,notice_epoch,issued_at,
        (SELECT outcome FROM handoff_check WHERE token=h.token ORDER BY sequence DESC LIMIT 1) AS last_check
        FROM search_handoff AS h WHERE (? IS NULL OR h.revision=?)
        ORDER BY h.epoch DESC,h.notice_epoch DESC,h.token LIMIT ?
    ''', (rev, rev, limit)).fetchall()
    return {'handoffs': [dict(row) for row in rows]}


def response_delta(before, after):
    previous = {row['id']: row for row in before['matches']}
    current = {row['id']: row for row in after['matches']}
    return {
        'added': sorted(current.keys() - previous.keys()),
        'removed': sorted(previous.keys() - current.keys()),
        'updated': sorted(key for key in previous.keys() & current.keys() if previous[key] != current[key]),
    }
