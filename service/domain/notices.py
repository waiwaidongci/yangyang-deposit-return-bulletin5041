"""Manage independent, dated restrictions without republishing the source index."""
from datetime import date

from ..errors import ServiceError
from . import revisions


def configure(db):
    db.execute('''
        CREATE TABLE IF NOT EXISTS operational_notice(
            notice TEXT PRIMARY KEY,
            target TEXT NOT NULL,
            start_day TEXT NOT NULL,
            end_day TEXT,
            effect TEXT NOT NULL CHECK(effect IN ('suppress','warn')),
            reason TEXT NOT NULL,
            opened INTEGER NOT NULL UNIQUE,
            closed INTEGER UNIQUE,
            close_reason TEXT
        )
    ''')
    db.execute('CREATE INDEX IF NOT EXISTS notice_target_day ON operational_notice(target,start_day,end_day)')
    db.execute('CREATE TABLE IF NOT EXISTS notice_epoch(slot INTEGER PRIMARY KEY CHECK(slot=1), value INTEGER NOT NULL)')
    db.execute('INSERT OR IGNORE INTO notice_epoch VALUES(1,0)')


def day(value, label='day'):
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError(f'{label} must be a calendar date YYYY-MM-DD')
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f'{label} must be a calendar date YYYY-MM-DD') from exc
    if parsed.isoformat() != value:
        raise ValueError(f'{label} must be a calendar date YYYY-MM-DD')
    return value


def current(db):
    return db.execute('SELECT value FROM notice_epoch WHERE slot=1').fetchone()[0]


def advance(db):
    db.execute('UPDATE notice_epoch SET value=value+1 WHERE slot=1')
    return current(db)


def check_epoch(data, version):
    expected = data.get('expected_notice_epoch')
    if type(expected) is not int or expected < 0:
        raise ValueError('expected_notice_epoch must be a nonnegative integer')
    if expected != version:
        raise ServiceError(409, 'notice_epoch_changed', 'Reload the operational restrictions')


def reason(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 180:
        raise ValueError('reason must contain 1–180 characters')
    return value.strip()


def add(db, data):
    identifier = revisions.key(data.get('notice'), 'notice')
    target = revisions.key(data.get('target'), 'target')
    start = day(data.get('from'), 'from')
    end = data.get('until')
    if end is not None and day(end, 'until') <= start:
        raise ValueError('until must be later than from')
    effect = data.get('effect')
    if effect not in ('suppress', 'warn'):
        raise ValueError('effect must be suppress or warn')
    detail = reason(data.get('reason'))
    fields = (target, start, end, effect, detail)
    existing = db.execute('''
        SELECT target,start_day,end_day,effect,reason,closed,opened FROM operational_notice WHERE notice=?
    ''', (identifier,)).fetchone()
    if existing:
        if tuple(existing)[:5] != fields or existing['closed'] is not None:
            raise ServiceError(409, 'notice_reused', 'Notice ID identifies different or closed restrictions')
        return {'notice': identifier, 'notice_epoch': current(db), 'opened': existing['opened']}
    check_epoch(data, current(db))
    epoch = advance(db)
    db.execute('''
        INSERT INTO operational_notice(notice,target,start_day,end_day,effect,reason,opened)
        VALUES(?,?,?,?,?,?,?)
    ''', (identifier, *fields, epoch))
    return {'notice': identifier, 'notice_epoch': epoch, 'opened': epoch}


def close(db, data):
    identifier = revisions.key(data.get('notice'), 'notice')
    detail = reason(data.get('reason'))
    row = db.execute('SELECT closed,close_reason FROM operational_notice WHERE notice=?', (identifier,)).fetchone()
    if row is None:
        raise ServiceError(404, 'notice_unknown', 'Notice was not found')
    if row['closed'] is not None:
        if row['close_reason'] != detail:
            raise ServiceError(409, 'notice_closed', 'The recorded closure cannot be amended')
        return {'notice': identifier, 'notice_epoch': current(db), 'closed': row['closed']}
    check_epoch(data, current(db))
    epoch = advance(db)
    db.execute('UPDATE operational_notice SET closed=?,close_reason=? WHERE notice=?', (epoch, detail, identifier))
    return {'notice': identifier, 'notice_epoch': epoch, 'closed': epoch}


def for_day(db, when, epoch):
    day(when)
    rows = db.execute('''
        SELECT notice,target,effect,reason FROM operational_notice
        WHERE opened<=? AND (closed IS NULL OR closed>?) AND start_day<=?
        AND (end_day IS NULL OR end_day>?)
        ORDER BY target,CASE effect WHEN 'suppress' THEN 0 ELSE 1 END,opened,notice
    ''', (epoch, epoch, when, when))
    result = {}
    for row in rows:
        node = {'notice': row['notice'], 'effect': row['effect'], 'reason': row['reason']}
        result.setdefault(row['target'], []).append(node)
    return result


def apply(candidates, restrictions):
    visible, suppressed = [], []
    for hit in candidates:
        matched = restrictions.get(hit['id'], [])
        if any(notice['effect'] == 'suppress' for notice in matched):
            suppressed.append({'id': hit['id'], 'notices': matched})
        else:
            visible.append(dict(hit, notices=matched))
    return visible, suppressed


def listing(db, data):
    target = data.get('target')
    if target is not None:
        revisions.key(target, 'target')
    since = data.get('after_epoch', 0)
    if type(since) is not int or not 0 <= since <= 2**63 - 1:
        raise ValueError('after_epoch must be a nonnegative integer')
    limit = data.get('limit', 20)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('limit must be from 1 to 100')
    rows = db.execute('''
        SELECT * FROM operational_notice WHERE (? IS NULL OR target=?) AND opened>?
        ORDER BY opened LIMIT ?
    ''', (target, target, since, limit + 1)).fetchall()
    return {'notice_epoch': current(db), 'notices': [dict(row) for row in rows[:limit]],
            'next_after_epoch': rows[limit - 1]['opened'] if len(rows) > limit else None}
