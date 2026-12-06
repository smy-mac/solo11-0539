"""Strict JSON contracts and canonical exact numbers."""
import json
import re
from fractions import Fraction
from fractions import Fraction as F


class Rejected(ValueError):
    pass


def exact(value):
    if type(value) is int or (isinstance(value, str) and
                              re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+|[0-9]+/[0-9]+)', value)):
        try:
            result = Fraction(value)
            if max(abs(result.numerator), result.denominator) <= 1_000_000:
                return result
        except (ValueError, ZeroDivisionError):
            pass
    raise Rejected('invalid exact number')


def number(low, high):
    def check(value):
        result = exact(value)
        if not low <= result <= high:
            raise Rejected(f'number outside [{low},{high}]')
        return str(result)
    return check


def integer(low, high=None):
    def check(value):
        if type(value) is not int or value < low or (high is not None and value > high):
            raise Rejected('integer outside domain')
        return value
    return check


def boolean(value):
    if type(value) is not bool:
        raise Rejected('expected boolean')
    return value


def text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise Rejected('expected nonempty text, at most 256 characters')
    return value


def choice(*values):
    def check(value):
        if value not in values:
            raise Rejected(f'expected one of {values}')
        return value
    return check


def record(**fields):
    def check(value):
        if not isinstance(value, dict) or value.keys() != fields.keys():
            raise Rejected(f'expected fields {", ".join(fields)}')
        return {key: validate(value[key]) for key, validate in fields.items()}
    return check


def nullable(check):
    return lambda value: None if value is None else check(value)


def pump(value):
    if isinstance(value, dict) and value.get('action') == 'hold':
        return record(action=choice('hold'))(value)
    return record(action=choice('fault', 'repair'), generation=integer(1))(value)


branch = record(inlet_pressure=number(200, 400), inlet_temperature=number(250, 350),
                ambient_temperature=number(250, 350), heat=number(0, 40), reset=boolean)
reading = nullable(record(volume=number(0, 30), pressure=number(100, 400),
                          temperature=number(250, 350), trusted=boolean))
def model(value):
    if type(value) is not int or value != 1:
        raise Rejected('unknown model version')
    return value
reg_fields = dict(demand=number(0, 20), branches=record(A=branch, B=branch))
odor_fields = dict(pump=pump, refill=number(0, 100))
common = dict(scene_id=text, event_id=text, expected_version=integer(0))
physical = dict(common, tick=integer(1, 1000))
step = dict(physical, action=choice('step'))
quantity = number(0, 20)
supply = choice('NO_DEMAND', 'FULL', 'SHORT')


def _exact_bounded(value, low, high):
    result = exact(value)
    if not low <= result <= high:
        raise Rejected(f'number outside [{low},{high}]')
    return str(result)


TOPOLOGY_HEADER_TOKENS = {'header', 'manifold', 'shared-header', 'shared_header',
                          'header-manifold', 'header_manifold', 'joint-header',
                          'joint_header', 'header-scene', 'header_scene', '汇管'}
TOPOLOGY_FIXED_TOKENS = {'fixed', 'standard', 'baseline', 'fixed-outlet',
                         'fixed_outlet', 'fixed-pressure', 'fixed_pressure', '固定'}


def topology(value):
    if isinstance(value, bool):
        return 'header' if value else 'fixed'
    if isinstance(value, str):
        token = value.strip().lower().replace(' ', '-')
        if token in TOPOLOGY_HEADER_TOKENS or value.strip() in TOPOLOGY_HEADER_TOKENS:
            return 'header'
        if token in TOPOLOGY_FIXED_TOKENS or value.strip() in TOPOLOGY_FIXED_TOKENS:
            return 'fixed'
    raise Rejected('unknown scene topology')


HEADER_WITNESS_KEYS = ('header_witness', 'header_pressure_witness', 'pressure_witness',
                       'witness_pressure', 'witness_interval', 'header_interval',
                       'pressure_interval', 'witness')
HEADER_SETTLE_KEYS = ('header_settle', 'header_settlement', 'settle_convention',
                      'settling_convention', 'settle', 'settling', 'convention',
                      'startup_convention')

SETTLE_TOKENS = {
    'previous': 'previous', 'prev': 'previous', 'last': 'previous',
    'last-tick': 'previous', 'last_tick': 'previous',
    'previous-tick': 'previous', 'previous_tick': 'previous', '上拍': 'previous',
    'empty': 'empty', 'empty-pipe': 'empty', 'empty_pipe': 'empty',
    'emptypipe': 'empty', 'air': 'empty', '空管': 'empty',
    'dispatch': 'dispatch', 'steady': 'dispatch', 'steady-dispatch': 'dispatch',
    'steady_dispatch': 'dispatch', 'full': 'dispatch', 'full-supply': 'dispatch',
    'max-supply': 'dispatch', '足额': 'dispatch', '调度': 'dispatch',
}


def header_witness(value):
    if isinstance(value, dict):
        pair = None
        for low_key, high_key in (('low', 'high'), ('lo', 'hi'), ('min', 'max'),
                                  ('lower', 'upper'), ('from', 'to')):
            if low_key in value and high_key in value:
                pair = (value[low_key], value[high_key])
                break
        if pair is None:
            raise Rejected('header witness must be a [low, high] closed interval')
        value = list(pair)
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise Rejected('header witness must be a [low, high] closed interval')
    low = _exact_bounded(value[0], 100, 400)
    high = _exact_bounded(value[1], 100, 400)
    if F(low) > F(high):
        raise Rejected('header witness requires low <= high')
    return [low, high]


def header_settle(value):
    if not isinstance(value, str):
        raise Rejected('unknown header settle convention')
    token = value.strip().lower().replace(' ', '-')
    normalized = SETTLE_TOKENS.get(token) or SETTLE_TOKENS.get(value.strip())
    if normalized is None:
        raise Rejected('unknown header settle convention')
    return normalized


def seed(value):
    if not isinstance(value, dict):
        raise Rejected('expected JSON object')
    mode = choice('joint', 'regulate', 'odorize', 'custody')(value.get('mode'))
    fields = dict(common, mode=choice(mode), model_version=model)
    if mode in ('joint', 'odorize'):
        fields.update(inventory=number(0, 100), retained=number(0, 1_000_000))
    missing = [key for key in fields if key not in value]
    if missing:
        raise Rejected(f'expected fields {", ".join(fields)} (missing {", ".join(missing)})')
    result = record(**fields)({key: value[key] for key in fields})
    topology_value = None
    for key in ('topology', 'topology_mode', 'scene_topology'):
        if key in value:
            topology_value = value[key]
            break
    if topology_value is None and value.get('header') is True:
        topology_value = True
    if topology_value is None and value.get('manifold') is True:
        topology_value = True
    result['topology'] = topology(topology_value) if topology_value is not None else 'fixed'
    if result['topology'] == 'header' and mode != 'joint':
        raise Rejected('header topology requires a joint scene')
    allowed_extra = {'topology', 'topology_mode', 'scene_topology', 'header', 'manifold'}
    unexpected = set(value) - set(fields) - allowed_extra
    if unexpected:
        raise Rejected(f'unexpected fields {sorted(unexpected)}')
    return result


def tick_payload(value):
    if not isinstance(value, dict):
        raise Rejected('expected JSON object')
    core_fields = dict(physical, **reg_fields, **odor_fields, reading=reading)
    missing = [key for key in core_fields if key not in value]
    if missing:
        raise Rejected(f'expected fields {", ".join(core_fields)} (missing {", ".join(missing)})')
    core = record(**core_fields)({key: value[key] for key in core_fields})
    witness_raw = next((value[key] for key in HEADER_WITNESS_KEYS if key in value), None)
    settle_raw = next((value[key] for key in HEADER_SETTLE_KEYS if key in value), None)
    optional_keys = set(HEADER_WITNESS_KEYS) | set(HEADER_SETTLE_KEYS)
    leftover = set(value) - set(core_fields) - optional_keys
    witness_tokens = ('witness', 'interval', 'band', 'window', 'range', '见证', '区间')
    settle_tokens = ('settle', 'convention', 'startup', '起稳', '口径')
    for key in sorted(leftover):
        lowered = key.lower()
        if witness_raw is None and any(token in lowered or token in key for token in witness_tokens):
            witness_raw = value[key]
            optional_keys.add(key)
        elif settle_raw is None and any(token in lowered or token in key for token in settle_tokens):
            settle_raw = value[key]
            optional_keys.add(key)
        else:
            raise Rejected(f'unexpected fields {sorted(leftover)}')
    if witness_raw is not None:
        core['header_witness'] = header_witness(witness_raw)
    if settle_raw is not None:
        core['header_settle'] = header_settle(settle_raw)
    return core


def normalize(command, value):
    if not isinstance(value, dict):
        raise Rejected('expected JSON object')
    if command == 'seed':
        return seed(value)
    if command == 'tick':
        return tick_payload(value)
    if command == 'regulate':
        return record(**step, **reg_fields)(value)
    if command == 'odorize':
        return record(**step, **odor_fields, quantity=quantity, source=text)(value)
    if command == 'custody' and value.get('action') == 'revise':
        return record(**physical, action=choice('revise'), reading_revision=integer(1),
                      reason=text, reading=reading)(value)
    if command == 'custody':
        result = record(**step, quantity=quantity, supply=supply, source=text,
                        concentration=nullable(number(0, 1_000_000)), reading=reading)(value)
        has_flow = result['quantity'] != '0'
        if ((result['concentration'] is not None) != has_flow or
            (result['supply'] == 'FULL' and not has_flow) or
            (result['supply'] == 'NO_DEMAND' and has_flow)):
            raise Rejected('inconsistent quantity, supply or concentration')
        return result
    raise Rejected('unknown command')


def load(path):
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise Rejected(f'duplicate field {key}')
            obj[key] = value
        return obj

    def invalid(token):
        raise Rejected(f'invalid JSON number {token}')

    with open(path, encoding='utf-8') as stream:
        return json.load(stream, object_pairs_hook=unique, parse_constant=invalid,
                         parse_float=invalid)
