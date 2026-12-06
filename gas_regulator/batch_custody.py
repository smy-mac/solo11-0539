"""Staged cells, batch sign-off and vehicle pickup for joint custody drills.

A staged joint scene never settles a physical tick on its own: every tick is
isolated as one cell and only an explicitly signed continuous batch can later
be loaded as a whole. All volume and mass arithmetic uses exact Fractions.
"""
import json
from fractions import Fraction as F

from .inputs import Rejected
from .odorize import classify
from .storage import pack


FIRST_BATCH_MIN = 'FIRST_BATCH_MIN'
MAX_BATCH_MIN = 'MAX_BATCH_MIN'


class ReplayReceipt(Exception):
    """A replayed pickup reuses an already committed request receipt."""

    def __init__(self, receipt):
        super().__init__('pickup already committed')
        self.receipt = receipt


def meter_price(db, scene):
    return F(json.loads(db.execute('SELECT config FROM meters WHERE scene=?',
                                   (scene,)).fetchone()[0])['price'])


def standard_volume(config, reading):
    """Trusted meter standard volume under P*V/T, or None when unavailable."""
    if reading is None:
        return None, ['MISSING_READING']
    standard = (F(reading['volume']) * F(reading['pressure']) / F(config['reference_pressure'])
                * F(config['reference_temperature']) / F(reading['temperature']))
    reasons = []
    if not reading['trusted']:
        reasons.append('UNTRUSTED_READING')
    return standard, reasons


def evaluate(db, scene, tick, version, regulation, odor, reading):
    """Freeze the physical tick as one isolated cell and record batch eligibility."""
    config = json.loads(db.execute('SELECT config FROM meters WHERE scene=?', (scene,)).fetchone()[0])
    quantity = F(regulation['quantity'])
    mass = F(odor['released'])
    concentration = F(odor['concentration']) if odor['concentration'] is not None else None
    standard, reasons = standard_volume(config, reading)
    if regulation['supply'] != 'FULL' or not quantity:
        reasons.append('SUPPLY_SHORT')
    if reading is not None and standard != quantity:
        reasons.append('VOLUME_MISMATCH')
    eligible = not reasons
    record = dict(volume=str(quantity), mass=str(mass),
                  concentration=None if concentration is None else str(concentration),
                  concentration_class=classify(concentration), eligible=eligible, reasons=reasons,
                  standard=None if standard is None else str(standard), reading=reading,
                  supply=regulation['supply'])
    db.execute('INSERT INTO staging VALUES (?,?,?,?,?,?,?,?)',
               (scene, tick, version, int(eligible), str(quantity), str(mass),
                None if concentration is None else str(concentration), pack(reasons)))
    return dict(status='STAGED' if eligible else 'HELD', reasons=reasons, staging=record)


def _staged_rows(db, scene, first_tick, last_tick):
    rows = db.execute('''SELECT tick, eligible, volume, mass FROM staging
                         WHERE scene=? AND tick BETWEEN ? AND ? ORDER BY tick''',
                      (scene, first_tick, last_tick)).fetchall()
    return [dict(tick=row['tick'], eligible=bool(row['eligible']),
                 volume=F(row['volume']), mass=F(row['mass'])) for row in rows]


def _within(volume, mass):
    """Closed concentration band [3/2, 5/2] mg/Sm3, compared without division."""
    return 2 * mass >= 3 * volume and 2 * mass <= 5 * volume


def _feasible(volume, mass, capacity):
    return volume <= capacity and _within(volume, mass)


def _partition_first_batch_min(cells, capacity):
    """Minimum batch count; ties go to the smallest first batch."""
    n = len(cells)
    prefix_v = [F(0)] * (n + 1)
    prefix_m = [F(0)] * (n + 1)
    for index, cell in enumerate(cells):
        prefix_v[index + 1] = prefix_v[index] + cell['volume']
        prefix_m[index + 1] = prefix_m[index] + cell['mass']

    def range_ok(start, end):
        return _feasible(prefix_v[end] - prefix_v[start],
                         prefix_m[end] - prefix_m[start], capacity)

    need = [n + 1] * (n + 1)
    need[n] = 0
    for start in range(n - 1, -1, -1):
        for end in range(start + 1, n + 1):
            if range_ok(start, end) and need[end] + 1 < need[start]:
                need[start] = need[end] + 1
    if need[0] > n:
        return None
    cuts, start = [], 0
    while start < n:
        chosen = next(end for end in range(start + 1, n + 1)
                      if range_ok(start, end) and need[end] == need[start] - 1)
        cuts.append(chosen)
        start = chosen
    return cuts


def _partition_max_batch_min(cells, capacity):
    """Minimum batch count; ties go to the smallest maximum batch volume."""
    n = len(cells)
    prefix_v = [F(0)] * (n + 1)
    prefix_m = [F(0)] * (n + 1)
    for index, cell in enumerate(cells):
        prefix_v[index + 1] = prefix_v[index] + cell['volume']
        prefix_m[index + 1] = prefix_m[index] + cell['mass']
    feasible_ranges = {}
    for start in range(n):
        for end in range(start + 1, n + 1):
            volume = prefix_v[end] - prefix_v[start]
            if volume <= capacity and _within(volume, prefix_m[end] - prefix_m[start]):
                feasible_ranges[(start, end)] = volume

    def min_count(limit):
        reach = [n + 1] * (n + 1)
        reach[n] = 0
        for start in range(n - 1, -1, -1):
            for end in range(start + 1, n + 1):
                volume = feasible_ranges.get((start, end))
                if volume is not None and volume <= limit and reach[end] + 1 < reach[start]:
                    reach[start] = reach[end] + 1
        return reach[0]

    baseline = min_count(capacity)
    if baseline > n:
        return None
    limits = sorted({volume for volume in feasible_ranges.values() if volume <= capacity})
    low, high = 0, len(limits) - 1
    while low < high:
        middle = (low + high) // 2
        if min_count(limits[middle]) == baseline:
            high = middle
        else:
            low = middle + 1
    limit = limits[low]
    reach = [n + 1] * (n + 1)
    first_end = [None] * (n + 1)
    reach[n] = 0
    for start in range(n - 1, -1, -1):
        for end in range(start + 1, n + 1):
            volume = feasible_ranges.get((start, end))
            if volume is not None and volume <= limit and reach[end] + 1 < reach[start]:
                reach[start] = reach[end] + 1
                first_end[start] = end
    cuts, start = [], 0
    while start < n:
        end = first_end[start]
        cuts.append(end)
        start = end
    return cuts


def partition(cells, capacity, policy):
    if policy == FIRST_BATCH_MIN:
        return _partition_first_batch_min(cells, capacity)
    return _partition_max_batch_min(cells, capacity)


def sign(db, scene, version, payload):
    first_tick, last_tick = payload['first_tick'], payload['last_tick']
    if last_tick < first_tick:
        raise Rejected('tick range is reversed')
    capacity = F(payload['capacity'])
    if capacity <= 0:
        raise Rejected('capacity must be positive')
    reported = db.execute('SELECT MAX(tick) AS tick FROM staging WHERE scene=?',
                          (scene,)).fetchone()['tick']
    if reported is None or first_tick < 1 or last_tick > reported:
        raise Rejected('tick range is outside reported physical ticks')
    cells = _staged_rows(db, scene, first_tick, last_tick)
    if [cell['tick'] for cell in cells] != list(range(first_tick, last_tick + 1)):
        raise Rejected('tick range is not a continuous reported segment')
    blocked = [cell['tick'] for cell in cells if not cell['eligible']]
    if blocked:
        raise Rejected(f'ticks cannot join a batch: {blocked}')
    bound = [row['tick'] for row in db.execute(
        'SELECT tick FROM batch_members WHERE scene=? AND tick BETWEEN ? AND ? ORDER BY tick',
        (scene, first_tick, last_tick)).fetchall()]
    if bound:
        raise Rejected(f'ticks already signed into a batch: {bound}')
    cuts = partition(cells, capacity, payload['policy'])
    if cuts is None:
        raise Rejected('no feasible batch partition covers the whole segment')
    next_no = db.execute('SELECT COALESCE(MAX(batch_no),0)+1 FROM batches WHERE scene=?',
                         (scene,)).fetchone()[0]
    batches, start = [], 0
    for cut in cuts:
        members = cells[start:cut]
        volume = sum((cell['volume'] for cell in members), F(0))
        mass = sum((cell['mass'] for cell in members), F(0))
        batch_no = next_no + len(batches)
        concentration = mass / volume
        db.execute('INSERT INTO batches VALUES (?,?,?,?,?,?)',
                   (scene, batch_no, version, str(volume), str(mass), str(concentration)))
        db.executemany('INSERT INTO batch_members VALUES (?,?,?)',
                       [(scene, batch_no, cell['tick']) for cell in members])
        batches.append(dict(batch_no=batch_no, ticks=[cell['tick'] for cell in members],
                            volume=str(volume), mass=str(mass),
                            concentration=str(concentration)))
        start = cut
    head = batches[0]
    return dict(status='SIGNED', reasons=[], batches=batches, policy=payload['policy'],
                capacity=str(capacity),
                first_batch=dict(batch_no=head['batch_no'], ticks=head['ticks'],
                                 volume=head['volume'], required_vehicle=head['volume']))


def pickup(db, scene, version, payload, *, replay=False):
    batch_no = payload['batch_no']
    row = db.execute('SELECT * FROM batches WHERE scene=? AND batch_no=?',
                     (scene, batch_no)).fetchone()
    if row is None:
        raise Rejected('unknown batch number')
    done = db.execute('SELECT receipt, version FROM pickups WHERE scene=? AND batch_no=?',
                      (scene, batch_no)).fetchone()
    if done is not None:
        if replay:
            raise ReplayReceipt(json.loads(done['receipt']))
        raise Rejected('batch has already been picked up')
    capacity = F(payload['capacity'])
    volume = F(row['volume'])
    if capacity < volume:
        raise Rejected('vehicle capacity is too small for this batch')
    members = [entry['tick'] for entry in db.execute(
        'SELECT tick FROM batch_members WHERE scene=? AND batch_no=? ORDER BY tick',
        (scene, batch_no)).fetchall()]
    amount = volume * meter_price(db, scene)
    receipt = dict(status='DELIVERED', reasons=[], batch_no=batch_no, ticks=members,
                   volume=row['volume'], mass=row['mass'], concentration=row['concentration'],
                   vehicle=payload['vehicle'], capacity=str(capacity),
                   amount=str(amount), accepted=row['volume'])
    db.execute('INSERT INTO pickups VALUES (?,?,?,?,?)',
               (scene, batch_no, version, str(capacity), pack(receipt)))
    return receipt


def ledger(db, scene):
    """Persistent batch and delivery view used by show and audit."""
    batches = []
    for row in db.execute('SELECT * FROM batches WHERE scene=? ORDER BY batch_no', (scene,)):
        members = [entry['tick'] for entry in db.execute(
            'SELECT tick FROM batch_members WHERE scene=? AND batch_no=? ORDER BY tick',
            (scene, row['batch_no']))]
        picked = db.execute('SELECT receipt FROM pickups WHERE scene=? AND batch_no=?',
                            (scene, row['batch_no'])).fetchone()
        batches.append(dict(batch_no=row['batch_no'], ticks=members, volume=row['volume'],
                            mass=row['mass'], concentration=row['concentration'],
                            status='DELIVERED' if picked else 'SIGNED',
                            pickup=json.loads(picked['receipt']) if picked else None))
    delivered = sum((F(batch['volume']) for batch in batches if batch['status'] == 'DELIVERED'), F(0))
    return dict(batches=batches, accepted=str(delivered),
                amount=str(delivered * meter_price(db, scene)))
