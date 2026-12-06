"""Pump lifecycle, inventory and one-cell mass transport."""
import json
from fractions import Fraction as F

from .inputs import Rejected
from .storage import pack


CAPACITY = 100
DENSITY = 2
PUMP_LIMIT = 20
TARGET = 2


def classify(concentration):
    if concentration is None:
        return 'NO_FLOW'
    if concentration < F(3, 2):
        return 'LOW'
    if concentration > F(5, 2):
        return 'HIGH'
    return 'IN_RANGE'


def initialize(db, scene, payload):
    db.execute('INSERT INTO pumps VALUES (?,?)',
               (scene, pack(dict(status='READY', generation=1, inventory=payload['inventory']))))
    db.execute('INSERT INTO retention VALUES (?,?)', (scene, payload['retained']))


def transition(previous, action):
    if action['action'] == 'hold':
        return previous['status'], previous['generation']
    if action['generation'] != previous['generation']:
        raise Rejected('pump generation conflict')
    expected, target = ('READY', 'FAULT') if action['action'] == 'fault' else ('FAULT', 'READY')
    if previous['status'] != expected:
        raise Rejected('invalid pump state for action')
    return target, previous['generation'] + 1


def compute(previous, old_mass, action, refill, quantity, source, draw=None):
    status, generation = transition(previous, action)
    inventory_before, refill = F(previous['inventory']), F(refill)
    available = inventory_before + refill
    if available > CAPACITY:
        raise Rejected('refill exceeds tank capacity')
    gas = F(quantity)
    target = TARGET * gas
    desired = target / DENSITY
    if draw is None:
        draw = min(desired, PUMP_LIMIT, available) if status == 'READY' else F(0)
        reasons = []
        if draw < desired:
            if status == 'FAULT':
                reasons.append('PUMP_FAULT')
            else:
                if desired > PUMP_LIMIT:
                    reasons.append('PUMP_LIMIT')
                if desired > available:
                    reasons.append('TANK_EMPTY' if not available else 'TANK_LIMIT')
    else:
        draw = F(draw)
        if draw < 0 or draw > PUMP_LIMIT:
            raise Rejected('scheduled draw outside pump limit')
        if status != 'READY' and draw:
            raise Rejected('scheduled draw requires a ready pump')
        if draw > available:
            raise Rejected('scheduled draw exceeds available inventory')
        reasons = ['ORDER_SCHEDULE'] if draw < desired else []
    released = old_mass if gas else F(0)
    concentration = released / gas if gas else None
    injected = DENSITY * draw
    new_mass = old_mass - released + injected
    state = dict(status=status, generation=generation, inventory=str(available - draw))
    data = dict(quantity=quantity, source=source, pump_before=previous, pump_after=state,
                action=action, refill=str(refill), draw=str(draw), target_mass=str(target),
                shortfall=str(target - injected), reasons=reasons, retained_before=str(old_mass),
                released=str(released), injected=str(injected), retained_after=str(new_mass),
                concentration=None if concentration is None else str(concentration),
                classification=classify(concentration))
    return state, new_mass, data


def step(db, scene, tick, payload, quantity, source, draw=None):
    previous = json.loads(db.execute('SELECT data FROM pumps WHERE scene=?', (scene,)).fetchone()[0])
    old_mass = F(db.execute('SELECT mass FROM retention WHERE scene=?', (scene,)).fetchone()[0])
    state, new_mass, data = compute(previous, old_mass, payload['pump'], payload['refill'],
                                    quantity, source, draw)
    db.execute('UPDATE pumps SET data=? WHERE scene=?', (pack(state), scene))
    db.execute('UPDATE retention SET mass=? WHERE scene=?', (str(new_mass), scene))
    db.execute('INSERT INTO odor_steps VALUES (?,?,?)', (scene, tick, pack(data)))
    return data
