"""Verify packaging bulletin eligibility using a check digit and dated market rules."""
from collections import defaultdict

from datetime import date
import re
import unicodedata

ACTION = 'check-deposit-barcode'
READY = 'returnable_packaging'
MATERIALS = ('glass', 'pet', 'aluminum', 'steel')
SCAN = re.compile(r'[0-9]{8}|[0-9]{12,14}')
MARKET = re.compile(r'[a-z]{2,8}(?:-[a-z]{2,10})?\Z')


def gtin(value):
    raw = ''.join(ch for ch in folded(field(value, 'barcode', 24)) if ch not in ' -')
    if not SCAN.fullmatch(raw):
        raise ValueError('barcode must use 8, 12, 13, or 14 digits')
    if set(raw) == {'0'}:
        raise ValueError('empty_packaging_barcode')
    total = sum(int(ch) * (3 if index % 2 == 0 else 1) for index, ch in enumerate(reversed(raw[:-1])))
    if (10 - total % 10) % 10 != int(raw[-1]):
        raise ValueError('barcode_check_digit_mismatch')
    return raw.zfill(14)


def market(value):
    result = folded(field(value, 'market', 20))
    if not MARKET.fullmatch(result):
        raise ValueError('market must identify the return jurisdiction')
    return result


def cents(value):
    if type(value) is not int or not 0 <= value <= 1000:
        raise ValueError('deposit_cents must be from 0 to 1000')
    return value


def capacity(value):
    if type(value) is not int or not 20 <= value <= 5000:
        raise ValueError('capacity_ml must be from 20 to 5000')
    return value


def clean_record(entry):
    from .notices import day
    code = gtin(entry.get('barcode'))
    zone = market(entry.get('market'))
    start = day(entry.get('from'), 'from')
    end = entry.get('until')
    if end is not None and day(end, 'until') <= start:
        raise ValueError('bulletin_period_reversed')
    amount = cents(entry.get('deposit_cents'))
    material = enum(entry.get('material'), MATERIALS, 'material')
    size = capacity(entry.get('capacity_ml'))
    return {'barcode': code, 'market': zone, 'from': start, 'until': end, 'deposit_cents': amount,
            'material': material, 'capacity_ml': size, 'bulletin': field(entry.get('bulletin'), 'bulletin')}


def active(row, when):
    return row['from'] <= when and (row['until'] is None or when < row['until'])


def select(rows, data):
    from .notices import day
    code = gtin(data.get('barcode'))
    zone = market(data.get('market'))
    when = day(data.get('day'))
    material = data.get('material')
    if material is not None:
        enum(material, MATERIALS, 'material')
    size = data.get('capacity_ml')
    if size is not None:
        capacity(size)
    local = [row for row in rows if row['barcode'] == code and row['market'] == zone]
    elsewhere = sorted({row['market'] for row in rows if row['barcode'] == code and row['market'] != zone})
    hits = []
    excluded = {'scheduled': 0, 'expired': 0, 'packaging_mismatch': 0}
    for item in local:
        if not active(item, when):
            excluded['scheduled' if when < item['from'] else 'expired'] += 1
        elif (material is not None and material != item['material']) or (size is not None and size != item['capacity_ml']):
            excluded['packaging_mismatch'] += 1
        else:
            hits.append(dict(item, eligible=item['deposit_cents'] > 0))
    hits.sort(key=lambda row: (-date.fromisoformat(row['from']).toordinal(), row['id']))
    return hits, {'normalized_barcode': code, 'return_market': zone, 'other_markets': elsewhere, 'excluded': excluded}


def outcome(hits, data):
    if not hits:
        return 'no_local_packaging_bulletin'
    policies = {(row['deposit_cents'], row['material'], row['capacity_ml']) for row in hits}
    if len(policies) > 1:
        return 'conflicting_packaging_bulletins'
    return READY if hits[0]['eligible'] else 'published_as_nonreturnable'


def bulletin_compare(db, data):
    from . import records, revisions
    left = revisions.key(data.get('older'), 'older')
    right = revisions.key(data.get('newer'), 'newer')
    revisions.get(db, left)
    revisions.get(db, right)
    zone = market(data['market']) if data.get('market') else None
    before = {row['id']: row for row in records.load(db, left) if zone is None or row['market'] == zone}
    after = {row['id']: row for row in records.load(db, right) if zone is None or row['market'] == zone}
    changed = []
    for item in sorted(before.keys() | after.keys()):
        one = before.get(item)
        two = after.get(item)
        if one is None or two is None:
            change = 'withdrawn' if two is None else 'added'
        elif {k: v for k, v in one.items() if k != 'source_revision'} != {k: v for k, v in two.items() if k != 'source_revision'}:
            change = 'revised'
        else:
            continue
        changed.append({'id': item, 'status': change,
                        'before_deposit': one['deposit_cents'] if one else None,
                        'after_deposit': two['deposit_cents'] if two else None})
    return {'older': left, 'newer': right, 'changes': changed}


def overlapping_bulletins(db, data):
    from . import records, revisions
    revision = revisions.key(data.get('revision'))
    revisions.get(db, revision)
    zone = market(data.get('market'))
    groups = defaultdict(list)
    for row in records.load(db, revision):
        if row['market'] == zone:
            groups[row['barcode']].append(row)
    findings = []
    for barcode, rows in sorted(groups.items()):
        active = []
        for item in sorted(rows, key=lambda row: (row['from'], row['id'])):
            active = [row for row in active if row['until'] is None or row['until'] > item['from']]
            for other in active:
                if other['deposit_cents'] != item['deposit_cents']:
                    findings.append({'barcode': barcode, 'first': other['id'], 'second': item['id'],
                                     'overlap_starts': item['from']})
            active.append(item)
    return {'revision': revision, 'market': zone, 'conflicts': findings}


def field(value, label, max_length=100):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= max_length:
        raise ValueError(f'{label} must contain 1–{max_length} characters')
    if any(unicodedata.category(ch).startswith('C') for ch in value):
        raise ValueError(f'{label} contains disallowed control characters')
    return value.strip()



def folded(value):
    return unicodedata.normalize('NFKC', value).casefold()



def enum(value, options, label):
    if value not in options:
        raise ValueError(f'{label} must be one of {", ".join(options)}')
    return value
