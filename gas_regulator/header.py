"""Shared receiving-header reconciliation for manifold joint scenes.

Two regulation branches discharge into one receiving header.  In a plain
joint scene each branch uses the fixed outlet absolute pressure stored in its
config (200 kPa).  In a header scene both branches share one pending outlet
pressure ``P`` that must be reconciled with the actual combined flow ``Q`` by
the training-bench relation::

    P = 200 + 10 * Q

``P`` is absolute kPa and ``Q`` is the combined actual flow of A and B in
Sm3/min.  Every trial inside a tick starts from the tick-open branch accounts
(status/flow persisted by the previous committed tick); only the adopted
operating point is written back to the branch ledger.

All arithmetic is exact :class:`fractions.Fraction`; receipts carry the
canonical reduced strings used everywhere else in the package.
"""
import json
from fractions import Fraction as F

from . import regulate
from .inputs import Rejected
from .storage import pack

RELATION_INTERCEPT = F(200)
RELATION_SLOPE = F(10)
# Q <= demand <= 20, so any self-consistent P = 200 + 10Q lies in [200, 400].
PRESSURE_DOMAIN = (F(200), F(400))
ITERATION_LIMIT = 64

CONVENTION_PREVIOUS = 'previous'
CONVENTION_EMPTY = 'empty'
CONVENTION_DISPATCH = 'dispatch'

CONVENTION_ALIASES = {
    'previous': CONVENTION_PREVIOUS, 'prev': CONVENTION_PREVIOUS,
    'last': CONVENTION_PREVIOUS, 'last-tick': CONVENTION_PREVIOUS,
    'last_tick': CONVENTION_PREVIOUS, 'previous-tick': CONVENTION_PREVIOUS,
    'previous_tick': CONVENTION_PREVIOUS, '上拍': CONVENTION_PREVIOUS,
    'empty': CONVENTION_EMPTY, 'empty-pipe': CONVENTION_EMPTY,
    'empty_pipe': CONVENTION_EMPTY, 'emptypipe': CONVENTION_EMPTY,
    'air': CONVENTION_EMPTY, '空管': CONVENTION_EMPTY,
    'dispatch': CONVENTION_DISPATCH, 'steady': CONVENTION_DISPATCH,
    'steady-dispatch': CONVENTION_DISPATCH, 'steady_dispatch': CONVENTION_DISPATCH,
    'full': CONVENTION_DISPATCH, 'full-supply': CONVENTION_DISPATCH,
    'max-supply': CONVENTION_DISPATCH, '足额': CONVENTION_DISPATCH,
    '调度': CONVENTION_DISPATCH,
}

WITNESS_KEYS = ('header_witness', 'header_pressure_witness', 'pressure_witness',
                'witness_pressure', 'witness_interval', 'header_interval',
                'pressure_interval', 'witness')
SETTLE_KEYS = ('header_settle', 'header_settlement', 'settle_convention',
               'settling_convention', 'settle', 'settling', 'convention',
               'startup_convention')


class HeaderNoCompatible(Rejected):
    """The witness interval contains no exact self-consistent operating point."""


def normalize_convention(value):
    if value is None:
        return CONVENTION_PREVIOUS
    if isinstance(value, str):
        key = value.strip().lower().replace(' ', '-')
        if key in CONVENTION_ALIASES:
            return CONVENTION_ALIASES[key]
        if value.strip() in CONVENTION_ALIASES:
            return CONVENTION_ALIASES[value.strip()]
    raise Rejected('unknown header settle convention')


def parse_witness(value):
    """Validate a ``[low, high]`` closed pressure witness, returning Fractions."""
    if value is None:
        return None
    if isinstance(value, dict):
        for low_key, high_key in (('low', 'high'), ('lo', 'hi'), ('min', 'max'),
                                  ('lower', 'upper'), ('from', 'to')):
            if low_key in value and high_key in value:
                value = [value[low_key], value[high_key]]
                break
        else:
            raise Rejected('header witness must be a [low, high] interval')
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise Rejected('header witness must be a [low, high] interval')
    lows = [_exact_pressure(value[0]), _exact_pressure(value[1])]
    if lows[0] > lows[1]:
        raise Rejected('header witness requires low <= high')
    return tuple(lows)


def _exact_pressure(value):
    if type(value) is int:
        result = F(value)
    elif isinstance(value, str):
        try:
            result = F(value)
        except (ValueError, ZeroDivisionError):
            raise Rejected('invalid header witness pressure')
        if max(abs(result.numerator), result.denominator) > 1_000_000:
            raise Rejected('header witness number too large')
    else:
        raise Rejected('header witness pressure must be an exact number')
    if not F(100) <= result <= F(400):
        raise Rejected('header witness pressure outside [100,400]')
    return result


def witness_from_payload(payload):
    for key in WITNESS_KEYS:
        if key in payload and payload[key] is not None:
            return parse_witness(payload[key])
    return None


def convention_from_payload(payload):
    for key in SETTLE_KEYS:
        if key in payload and payload[key] is not None:
            return normalize_convention(payload[key])
    return CONVENTION_PREVIOUS


def initialize(db, scene, payload=None):
    """Create the per-scene header account (idempotent)."""
    relation = dict(intercept=str(RELATION_INTERCEPT), slope=str(RELATION_SLOPE),
                    formula='P=200+10Q', pressure_unit='kPa_abs', flow_unit='Sm3/min')
    state = dict(adopted_pressure=str(RELATION_INTERCEPT),
                 convention=CONVENTION_PREVIOUS, start_source='EMPTY_PIPE',
                 last_tick=None, witness=None, last_block=None)
    db.execute('INSERT OR IGNORE INTO headers VALUES (?,?,?)',
               (scene, pack(relation), pack(state)))


def ensure(db, scene):
    row = db.execute('SELECT scene FROM headers WHERE scene=?', (scene,)).fetchone()
    if row is None:
        initialize(db, scene)
    return current_state(db, scene)


def is_header_scene(db, scene):
    return db.execute('SELECT 1 FROM headers WHERE scene=?', (scene,)).fetchone() is not None


def current_state(db, scene):
    row = db.execute('SELECT state FROM headers WHERE scene=?', (scene,)).fetchone()
    return None if row is None else json.loads(row['state'])


def _evaluate(configs, starts, branch_inputs, demand, pressure):
    """Run A-then-B allocation for one candidate P from tick-open accounts."""
    remaining = demand
    entries = {}
    for name in ('A', 'B'):
        entry = regulate.allocate(configs[name], starts[name],
                                  branch_inputs[name], demand, remaining,
                                  outlet_pressure=pressure)
        entries[name] = entry
        remaining = F(entry['unmet'])
    quantity = demand - remaining
    aggregate = regulate.build_aggregate(demand, entries)
    return dict(pressure=pressure, entries=entries, quantity=quantity,
                unmet=remaining, aggregate=aggregate)


def _consistent(pressure, trial):
    return pressure == RELATION_INTERCEPT + RELATION_SLOPE * trial['quantity']


def _critical_cuts(configs, starts, branch_inputs, demand):
    """All pressures where an allocation comparison can change regime.

    The allocator only depends on P through ``head = max(Pin-P, 0)``, the
    linear pressure loss, the freeze/thaw temperature gates and the min caps;
    the cuts below locate every crossing of those expressions.  They are used
    to partition the P axis into segments on which Q(P) is affine.
    """
    cuts = set(PRESSURE_DOMAIN)
    for name in ('A', 'B'):
        cfg = {k: F(v) for k, v in configs[name].items()}
        cond = branch_inputs[name]
        pin = F(cond['inlet_pressure'])
        tin = F(cond['inlet_temperature'])
        tamb = F(cond['ambient_temperature'])
        heat = F(cond['heat'])
        prev_flow = F(starts[name].get('flow', '0'))
        expansion = cfg['expansion']
        ambient_loss = cfg['ambient_loss'] * max(tin - tamb, F(0))
        # head clamp and head-limit cap crossings
        cuts.add(pin)
        cuts.add(pin - cfg['resistance'] * cfg['rated'])
        cuts.add(pin - cfg['resistance'] * (prev_flow + cfg['ramp']))
        # temperature gate crossings T(P) = freeze / thaw, head-positive region
        for threshold in (cfg['freeze'], cfg['thaw']):
            k = tin + heat - ambient_loss - threshold
            cuts.add(pin - k / expansion)
        # A-first allocation coupling: limit_A meets total demand
        cuts.add(pin - cfg['resistance'] * demand)
        # limit_A + limit_B = demand when both branches are head-limited
        other = 'B' if name == 'A' else 'A'
        pin_other = F(branch_inputs[other]['inlet_pressure'])
        r = cfg['resistance']
        cuts.add((pin + pin_other - r * demand) / 2)
        # head-limited branch against a constant cap of the other branch
        other_ramp = F(starts[other].get('flow', '0')) + F(configs[other]['ramp'])
        for cap in (cfg['rated'], other_ramp):
            cuts.add(pin - r * (demand - cap))
    return cuts


def enumerate_points(configs, starts, branch_inputs, demand, interval):
    """Return every exact self-consistent trial whose P lies in interval.

    A breakpoint partition makes Q(P) affine on each open segment; the
    fixed-point equation is then solved exactly there, and every candidate
    (including breakpoints, where strict freeze comparisons land) is
    re-evaluated and verified before it is returned.
    """
    lo, hi = interval
    raw_cuts = _critical_cuts(configs, starts, branch_inputs, demand)
    cuts = sorted({lo, hi, *[p for p in raw_cuts if lo <= p <= hi]})
    if cuts[0] != lo:
        cuts.insert(0, lo)
    if cuts[-1] != hi:
        cuts.append(hi)

    roots = {}

    def consider(pressure):
        trial = _evaluate(configs, starts, branch_inputs, demand, pressure)
        if _consistent(pressure, trial):
            roots[pressure] = trial

    for pressure in cuts:
        consider(pressure)

    for left, right in zip(cuts, cuts[1:]):
        if right <= left:
            continue
        p1 = left + (right - left) / 3
        p2 = left + 2 * (right - left) / 3
        q1 = _evaluate(configs, starts, branch_inputs, demand, p1)['quantity']
        q2 = _evaluate(configs, starts, branch_inputs, demand, p2)['quantity']
        slope_q = (q2 - q1) / (p2 - p1)
        denom = F(1) - RELATION_SLOPE * slope_q
        if denom != 0:
            p_star = (RELATION_INTERCEPT + RELATION_SLOPE * (q1 - slope_q * p1)) / denom
            if left < p_star < right:
                consider(p_star)
        elif q1 == q2:
            p_star = RELATION_INTERCEPT + RELATION_SLOPE * q1
            if left <= p_star <= right:
                consider(p_star)

    # Safety net: exact substitution from every cut and segment sample can
    # only confirm roots; it never invents one because each is re-verified.
    seeds = list(cuts)
    for left, right in zip(cuts, cuts[1:]):
        if right > left:
            seeds.append(left + (right - left) / 2)
    for seed in seeds:
        reached, _trace, kind = iterate_map(configs, starts, branch_inputs, demand, seed)
        if kind == 'fixed' and lo <= reached <= hi:
            consider(reached)
    return [roots[p] for p in sorted(roots)]


def iterate_map(configs, starts, branch_inputs, demand, seed, limit=ITERATION_LIMIT):
    """Repeat ``P <- 200 + 10 Q(P)`` from an exact seed.

    Trials always use the same tick-open accounts.  Returns
    ``(fixed_pressure_or_None, trace, kind)`` where kind is 'fixed', 'cycle'
    or 'cap'.
    """
    pressure = F(seed)
    trace = []
    seen = set()
    for _ in range(limit):
        trial = _evaluate(configs, starts, branch_inputs, demand, pressure)
        next_pressure = RELATION_INTERCEPT + RELATION_SLOPE * trial['quantity']
        trace.append(dict(pressure=str(pressure), quantity=str(trial['quantity']),
                          next_pressure=str(next_pressure),
                          fixed=next_pressure == pressure))
        if next_pressure == pressure:
            return pressure, trace, 'fixed'
        if pressure in seen:
            return None, trace, 'cycle'
        seen.add(pressure)
        pressure = next_pressure
    return None, trace, 'cap'


def _trace_summary(trace):
    return [dict(pressure=row['pressure'], quantity=row['quantity'],
                next_pressure=row['next_pressure']) for row in trace]


def _finalize_block(block, adopted):
    pressure, quantity = adopted['pressure'], adopted['quantity']
    required = RELATION_INTERCEPT + RELATION_SLOPE * quantity
    block['adopted_pressure'] = str(pressure)
    block['adopted_quantity'] = str(quantity)
    block['consistency'] = dict(required_pressure=str(required),
                                residual=str(pressure - required), exact=True)
    return block


def resolve(configs, starts, branch_inputs, demand, witness, convention, prior_state):
    """Choose the adopted header operating point for one tick.

    ``witness`` is ``(lo, hi)`` Fractions or None (full physical domain).
    ``prior_state`` is the persisted header account (or None for a scene
    without a header row).  Returns ``(adopted_trial, block)``.
    """
    interval = witness if witness is not None else PRESSURE_DOMAIN
    lo, hi = interval
    roots = enumerate_points(configs, starts, branch_inputs, demand, interval)
    root_pressures = [t['pressure'] for t in roots]

    block = dict(topology='header',
                 relation=dict(formula='P=200+10Q', intercept=str(RELATION_INTERCEPT),
                               slope=str(RELATION_SLOPE), pressure_unit='kPa_abs',
                               flow_unit='Sm3/min'),
                 witness=None if witness is None else [str(lo), str(hi)],
                 convention=convention,
                 compatible_points=[str(p) for p in root_pressures],
                 iteration=[], notes=[])

    if witness is not None and not roots:
        raise HeaderNoCompatible(
            f'HEADER_NO_COMPATIBLE_POINT: witness [{lo}, {hi}] kPa contains no exact '
            f'P=200+10Q operating point for this tick')

    prior_pressure = F(prior_state['adopted_pressure']) if prior_state else RELATION_INTERCEPT
    prior_tick = prior_state.get('last_tick') if prior_state else None

    if convention == CONVENTION_DISPATCH:
        adopted = max(roots, key=lambda t: (t['quantity'], t['pressure']))
        block.update(settle_basis='STEADY_DISPATCH', start_pressure=str(prior_pressure),
                     start_tick=prior_tick, selection='DISPATCH_MAX_FLOW',
                     maintained=False, switched=False)
        block['notes'].append('steady-state dispatch: maximum compatible combined flow')
        return adopted, _finalize_block(block, adopted)

    if convention == CONVENTION_EMPTY or prior_tick is None:
        seed = RELATION_INTERCEPT
        basis = 'EMPTY_PIPE'
    else:
        seed = prior_pressure
        basis = 'PREVIOUS_TICK'

    reached, trace, kind = iterate_map(configs, starts, branch_inputs, demand, seed)
    block['iteration'] = _trace_summary(trace)
    chosen = None
    selection = None
    maintained = False
    switched = False

    if kind == 'fixed' and reached is not None and lo <= reached <= hi:
        chosen = _find_root(roots, reached)
        if chosen is not None:
            selection = 'SETTLED_FROM_START'
            maintained = basis == 'PREVIOUS_TICK' and reached == seed
    if chosen is None:
        # The documented start point cannot settle inside the witness (or the
        # substitution cycled): switch to another compatible工况.  Settle from
        # the interval lower bound first; otherwise take the lowest root.
        switched = True
        boundary_seed = lo
        reached_b, trace_b, kind_b = iterate_map(
            configs, starts, branch_inputs, demand, boundary_seed)
        block['boundary_iteration'] = _trace_summary(trace_b)
        if kind_b == 'fixed' and reached_b is not None and lo <= reached_b <= hi:
            chosen = _find_root(roots, reached_b)
            if chosen is not None:
                selection = 'SWITCH_VIA_INTERVAL_LOWER_BOUND'
        if chosen is None:
            chosen = roots[0]
            selection = 'SWITCH_LOWEST_COMPATIBLE'
        block['notes'].append(
            f'{basis} start P={seed} does not settle to an admissible point; '
            'adopted another compatible operating point')
    elif basis == 'EMPTY_PIPE':
        block['notes'].append('settled by exact substitution from the 200 kPa empty header')
    elif maintained:
        block['notes'].append('previous tick header working point remains self-consistent')
    else:
        block['notes'].append('previous tick point not maintained; settled to another point')

    adopted = chosen
    block.update(settle_basis=basis, start_pressure=str(seed), start_tick=prior_tick,
                 selection=selection, maintained=maintained, switched=switched)
    return adopted, _finalize_block(block, adopted)


def _find_root(roots, pressure):
    for trial in roots:
        if trial['pressure'] == pressure:
            return trial
    return None


def apply_tick(db, scene, tick, payload):
    """Resolve and commit one header-scene tick inside the caller transaction."""
    ensure(db, scene)
    configs, starts = regulate.load_branch_accounts(db, scene)
    demand = F(payload['demand'])
    witness = witness_from_payload(payload)
    convention = convention_from_payload(payload)
    prior = current_state(db, scene)
    adopted, block = resolve(configs, starts, payload['branches'], demand,
                             witness, convention, prior)

    aggregate = dict(adopted['aggregate'])
    aggregate['outlet_pressure'] = str(adopted['pressure'])
    results = adopted['entries']
    regulate.persist_tick(db, scene, tick, aggregate, results)

    block['adopted_pressure'] = str(adopted['pressure'])
    block['adopted_quantity'] = str(adopted['quantity'])
    state = dict(adopted_pressure=str(adopted['pressure']), convention=convention,
                 start_source=block['settle_basis'], last_tick=tick,
                 witness=block['witness'], last_block=block)
    db.execute('UPDATE headers SET state=? WHERE scene=?', (pack(state), scene))
    return dict(aggregate, branches=results, header=block)
