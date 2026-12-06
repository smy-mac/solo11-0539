"""Frozen physical evidence, reading revisions and settlement journal."""
import json
from fractions import Fraction as F

from .inputs import Rejected
from .odorize import classify
from .storage import pack


CONFIG = dict(reference_pressure='100', reference_temperature='300', tolerance='1/10', price='3')


def initialize(db, scene):
    db.execute('INSERT INTO meters VALUES (?,?)', (scene, pack(CONFIG)))


def qualify(config, evidence, reading):
    quantity = F(evidence['quantity'])
    concentration = evidence['concentration']
    odor = classify(F(concentration) if concentration is not None else None)
    standard = error = None
    reasons = []
    header_pressure = evidence.get('header_pressure')
    if evidence['supply'] == 'SHORT':
        reasons.append('SUPPLY_SHORT')
    if not quantity:
        reasons.append('NO_FLOW')
    elif odor != 'IN_RANGE':
        reasons.append(f'ODOR_{odor}')
    if reading is None:
        reasons.append('MISSING_READING')
    else:
        standard = (F(reading['volume']) * F(reading['pressure']) / F(config['reference_pressure'])
                    * F(config['reference_temperature']) / F(reading['temperature']))
        error = abs(standard - quantity)
        if not reading['trusted']:
            reasons.append('UNTRUSTED_READING')
        if error > F(config['tolerance']):
            reasons.append('VOLUME_MISMATCH')
        if evidence['supply'] == 'NO_DEMAND' and standard > 0:
            reasons.append('NO_DEMAND_POSITIVE_READING')
        # A header-scene receipt table is the manifold meter: its absolute
        # pressure must equal the adopted shared header P, even when the
        # temperature/pressure-compensated standard volume matches exactly.
        if header_pressure is not None and F(reading['pressure']) != F(header_pressure):
            reasons.append('HEADER_PRESSURE_MISMATCH')
    status = 'NO_DELIVERY' if evidence['supply'] == 'NO_DEMAND' else 'HELD' if reasons else 'ELIGIBLE'
    accepted = standard if status == 'ELIGIBLE' else F(0)
    return dict(status=status, reasons=reasons, concentration_class=odor,
                standard=None if standard is None else str(standard),
                error=None if error is None else str(error),
                accepted=str(accepted), amount=str(accepted * F(config['price'])),
                header_pressure=None if header_pressure is None else str(header_pressure),
                meter_pressure=None if reading is None else str(F(reading['pressure'])))


def step(db, scene, tick, version, reading, evidence, *, joint=False):
    db.execute('INSERT INTO delivery_evidence VALUES (?,?,?,?)',
               (scene, tick, tick if joint else None, pack(evidence)))
    return append(db, scene, tick, version, reading, evidence, 1, 'INITIAL', None)


def revise(db, scene, version, payload):
    tick = payload['tick']
    evidence = db.execute('SELECT data FROM delivery_evidence WHERE scene=? AND tick=?',
                          (scene, tick)).fetchone()
    if evidence is None:
        raise Rejected('no committed custody evidence for tick')
    previous = db.execute('''SELECT reading_revision, data FROM qualifications
                             WHERE scene=? AND tick=? ORDER BY reading_revision DESC LIMIT 1''',
                          (scene, tick)).fetchone()
    if previous['reading_revision'] != payload['reading_revision']:
        raise Rejected('reading revision conflict')
    return append(db, scene, tick, version, payload['reading'], json.loads(evidence['data']),
                  previous['reading_revision'] + 1, payload['reason'], json.loads(previous['data']))


def append(db, scene, tick, version, reading, evidence, revision, reason, previous):
    config = json.loads(db.execute('SELECT config FROM meters WHERE scene=?', (scene,)).fetchone()[0])
    decision = qualify(config, evidence, reading)
    before = previous or dict(amount='0', accepted='0')
    difference = {field: str(F(decision[field]) - F(before[field])) for field in ('accepted', 'amount')}
    key = (scene, tick, revision)
    db.execute('INSERT INTO readings VALUES (?,?,?,?,?,?)', (*key, version, pack(reading), reason))
    db.execute('INSERT INTO qualifications VALUES (?,?,?,?)', (*key, pack(decision)))
    db.execute('INSERT INTO adjustments VALUES (?,?,?,?)', (*key, pack(difference)))
    return dict(decision, evidence=evidence, reading=reading, reading_revision=revision,
                reason=reason, previous_amount=before['amount'], previous_accepted=before['accepted'],
                delta=difference, totals=totals(db, scene))


def totals(db, scene, revision=None):
    if revision is None:
        revision = db.execute('SELECT COALESCE(MAX(version),0) FROM readings WHERE scene=?',
                              (scene,)).fetchone()[0]
    rows = db.execute('''SELECT r.tick, r.reading_revision, q.data AS decision, a.data AS delta
                         FROM readings r JOIN qualifications q USING(scene,tick,reading_revision)
                         JOIN adjustments a USING(scene,tick,reading_revision)
                         WHERE r.scene=? AND r.version<=? ORDER BY r.tick,r.reading_revision''',
                      (scene, revision))
    latest = {}
    journal = {'amount': F(0), 'accepted': F(0)}
    for row in rows:
        latest[row['tick']] = json.loads(row['decision'])
        for field, value in json.loads(row['delta']).items():
            journal[field] += F(value)
    values = {field: str(sum((F(entry[field]) for entry in latest.values()), F(0))) for field in journal}
    return dict(values, journal={field: str(value) for field, value in journal.items()})
