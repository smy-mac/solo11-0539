"""Supply orders: booking, extension and per-order reporting for joint scenes.

An order reserves up to six physical ticks starting at the scene's next tick.
Each tick spec carries a minimum standard volume, the expected joint conditions
(used only for planning) and the pump gears the schedule may draw from. Booking
and extension simulate the whole remaining order with the ordinary regulation,
pump, retention and custody rules and keep the lexicographically smallest
feasible draw vector: the operator saves odorant early so that later ticks and
late extensions still have a feasible arrangement. While an order is open, a
joint tick is a per-order report: the current tick is checked against the
actual conditions and reading, its draw is re-selected from the tick's gears,
and the report commits only if the remaining reservations stay feasible.
"""
import json
from fractions import Fraction as F

from . import custody, odorize, regulate
from .inputs import Rejected
from .storage import pack


MAX_TICKS = 6


def load(db, scene):
    row = db.execute('SELECT data FROM orders WHERE scene=?', (scene,)).fetchone()
    return None if row is None else json.loads(row['data'])


def save(db, scene, state):
    db.execute('INSERT OR REPLACE INTO orders VALUES (?,?)', (scene, pack(state)))


def view(state):
    position = state['position']
    return dict(status=state['status'], first_tick=state['first_tick'],
                pending_tick=state['first_tick'] + position if state['status'] == 'OPEN' else None,
                executed=[entry['executed'] for entry in state['ticks'][:position]],
                planned=[entry['planned'] for entry in state['ticks'][position:]])


def current(db, scene):
    state = load(db, scene)
    return None if state is None else view(state)


def setup(db, scene):
    configs, branches = {}, {}
    for row in db.execute('SELECT branch, config, state FROM branches WHERE scene=?', (scene,)):
        configs[row['branch']] = json.loads(row['config'])
        branches[row['branch']] = json.loads(row['state'])
    pump = json.loads(db.execute('SELECT data FROM pumps WHERE scene=?', (scene,)).fetchone()[0])
    retained = F(db.execute('SELECT mass FROM retention WHERE scene=?', (scene,)).fetchone()[0])
    meter = json.loads(db.execute('SELECT config FROM meters WHERE scene=?', (scene,)).fetchone()[0])
    return dict(configs=configs, branches=branches, pump=pump, retained=retained, meter=meter)


def attempt(context, payload, draw):
    """Simulate one tick with an exact draw; return the follow-on context or None."""
    demand = remaining = F(payload['demand'])
    states = {}
    for name in ('A', 'B'):
        entry = regulate.allocate(context['configs'][name], context['branches'][name],
                                  payload['branches'][name], demand, remaining)
        states[name] = {key: entry[key] for key in ('status', 'flow')}
        remaining = F(entry['unmet'])
    quantity = demand - remaining
    supply = 'NO_DEMAND' if not demand else 'SHORT' if remaining else 'FULL'
    status, generation = odorize.transition(context['pump'], payload['pump'])
    available = F(context['pump']['inventory']) + F(payload['refill'])
    if available > odorize.CAPACITY:
        raise Rejected('refill exceeds tank capacity')
    if draw > odorize.PUMP_LIMIT or draw > available or (status != 'READY' and draw):
        return None
    retained = context['retained']
    released = retained if quantity else F(0)
    concentration = released / quantity if quantity else None
    evidence = dict(quantity=str(quantity), supply=supply,
                    concentration=None if concentration is None else str(concentration))
    decision = custody.qualify(context['meter'], evidence, payload['reading'])
    if decision['status'] != 'ELIGIBLE':
        return None
    return dict(configs=context['configs'], branches=states,
                pump=dict(status=status, generation=generation, inventory=str(available - draw)),
                retained=retained - released + odorize.DENSITY * draw,
                meter=context['meter'], accepted=F(decision['accepted']))


def plan(context, specs, strict=False):
    """Pick the smallest feasible draw per tick, earliest tick first."""
    if not specs:
        return []
    spec, rest = specs[0], specs[1:]
    for draw in sorted(spec['draws']):
        try:
            outcome = attempt(context, spec['payload'], draw)
        except Rejected:
            if strict:
                raise
            continue
        if outcome is None or outcome['accepted'] < spec['min_volume']:
            continue
        tail = plan(outcome, rest)
        if tail is not None:
            return [draw] + tail
    return None


def spec(entry, payload=None):
    return dict(payload=entry['expected'] if payload is None else payload,
                min_volume=F(entry['min_volume']),
                draws=[F(draw) for draw in entry['draws']])


def planned_entry(entry, draw):
    return dict(min_volume=entry['min_volume'], draws=entry['draws'], expected=entry['expected'],
                planned=str(draw), executed=None)


def book(db, scene, payload, next_tick):
    state = load(db, scene)
    if state is not None and state['status'] == 'OPEN':
        raise Rejected('scene already has an open order')
    draws = plan(setup(db, scene), [spec(entry) for entry in payload['ticks']])
    if draws is None:
        raise Rejected('no feasible draw schedule fulfills the order')
    state = dict(status='OPEN', first_tick=next_tick, position=0,
                 ticks=[planned_entry(entry, draw)
                        for entry, draw in zip(payload['ticks'], draws)])
    save(db, scene, state)
    return dict(order=view(state))


def extend(db, scene, payload, next_tick):
    state = load(db, scene)
    if state is None or state['status'] != 'OPEN':
        raise Rejected('no open order to extend')
    position = state['position']
    if len(payload['ticks']) <= len(state['ticks']) - position:
        raise Rejected('extend must append at least one tick')
    if position + len(payload['ticks']) > MAX_TICKS:
        raise Rejected('order is limited to six ticks')
    draws = plan(setup(db, scene), [spec(entry) for entry in payload['ticks']])
    if draws is None:
        raise Rejected('no feasible draw schedule fulfills the order')
    state['ticks'][position:] = [planned_entry(entry, draw)
                                 for entry, draw in zip(payload['ticks'], draws)]
    save(db, scene, state)
    return dict(order=view(state))


def prepare(db, scene, number, payload):
    """Choose the draw schedule for the pending order tick, or None for an ordinary tick."""
    state = load(db, scene)
    if state is None or state['status'] != 'OPEN':
        return None
    position = state['position']
    if state['first_tick'] + position != number:
        raise Rejected('report does not match the pending order tick')
    specs = [spec(state['ticks'][position], payload)]
    specs += [spec(entry) for entry in state['ticks'][position + 1:]]
    draws = plan(setup(db, scene), specs, strict=True)
    if draws is None:
        raise Rejected('report cannot fulfill the open order')
    return [str(draw) for draw in draws]


def commit(db, scene, draws):
    state = load(db, scene)
    position = state['position']
    state['ticks'][position]['executed'] = draws[0]
    for entry, draw in zip(state['ticks'][position + 1:], draws[1:]):
        entry['planned'] = draw
    state['position'] = position + 1
    if state['position'] == len(state['ticks']):
        state['status'] = 'COMPLETED'
    save(db, scene, state)
    return view(state)
