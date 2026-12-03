"""Branch heat, latch transitions and ordered allocation."""
import json
from fractions import Fraction as F

from .storage import pack


CONFIG = dict(outlet_pressure='200', resistance='10', rated='10', ramp='10',
              expansion='2/25', ambient_loss='1/10', freeze='290', thaw='295')


def initialize(db, scene):
    db.executemany('INSERT INTO branches VALUES (?,?,?,?)',
                   [(scene, name, pack(CONFIG), pack(dict(status='READY', flow='0')))
                    for name in ('A', 'B')])


def allocate(config, previous, conditions, demand, remaining):
    c = {key: F(value) for key, value in config.items()}
    head = F(conditions['inlet_pressure']) - c['outlet_pressure']
    inlet, ambient, heat = (F(conditions[k]) for k in
                             ('inlet_temperature', 'ambient_temperature', 'heat'))
    pressure_loss = c['expansion'] * head
    ambient_loss = c['ambient_loss'] * max(inlet - ambient, 0)
    temperature = inlet + heat - pressure_loss - ambient_loss
    before = status = previous['status']
    reset = conditions['reset']
    reasons = []
    if before == 'FROZEN':
        if not reset:
            reasons.append('RESET_REQUIRED')
        else:
            if head <= 0:
                reasons.append('NO_PRESSURE_HEAD')
            if temperature < c['thaw']:
                reasons.append('BELOW_RESET_TEMPERATURE')
            if not reasons:
                status = 'READY'
                reasons.append('RESET_ACCEPTED')
    else:
        if reset:
            reasons.append('RESET_UNNECESSARY')
        if head > 0 and demand > 0 and temperature < c['freeze']:
            status = 'FROZEN'
            reasons.append('FROZE')
    head_limit = head / c['resistance']
    limit = (min(c['rated'], head_limit, F(previous['flow']) + c['ramp'])
             if status == 'READY' else F(0))
    flow = min(limit, remaining)
    return dict(conditions=conditions, before=before, status=status, reasons=reasons,
                previous_flow=previous['flow'], pressure_head=str(head), head_limit=str(head_limit),
                pressure_loss=str(pressure_loss), ambient_loss=str(ambient_loss),
                temperature=str(temperature), limit=str(limit), flow=str(flow),
                unmet=str(remaining - flow))


def step(db, scene, tick, payload):
    demand = remaining = F(payload['demand'])
    heat_total = F(0)
    results = {}
    for row in db.execute('SELECT * FROM branches WHERE scene=? ORDER BY branch', (scene,)).fetchall():
        name = row['branch']
        entry = allocate(json.loads(row['config']), json.loads(row['state']),
                         payload['branches'][name], demand, remaining)
        results[name] = entry
        remaining = F(entry['unmet'])
        heat_total += F(entry['temperature']) * F(entry['flow'])
        db.execute('UPDATE branches SET state=? WHERE scene=? AND branch=?',
                   (pack({k: entry[k] for k in ('status', 'flow')}), scene, name))
    quantity = demand - remaining
    supply = 'NO_DEMAND' if not demand else 'SHORT' if remaining else 'FULL'
    aggregate = dict(demand=str(demand), quantity=str(quantity), unmet=str(remaining), supply=supply,
                     outlet_temperature=str(heat_total / quantity) if quantity else None)
    db.execute('INSERT INTO regulation VALUES (?,?,?)', (scene, tick, pack(aggregate)))
    db.executemany('INSERT INTO branch_steps VALUES (?,?,?,?)',
                   [(scene, tick, name, pack(entry)) for name, entry in results.items()])
    return dict(aggregate, branches=results)
