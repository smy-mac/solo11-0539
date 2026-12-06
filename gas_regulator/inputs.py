"""Strict JSON contracts and canonical exact numbers."""
import json
import re
from fractions import Fraction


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


def seed(value):
    mode = choice('joint', 'regulate', 'odorize', 'custody')(value.get('mode'))
    fields = dict(common, mode=choice(mode), model_version=model)
    if mode in ('joint', 'odorize'):
        fields.update(inventory=number(0, 100), retained=number(0, 1_000_000))
    return record(**fields)(value)


def list_of(check):
    def validate(value):
        if not isinstance(value, list):
            raise Rejected('expected a JSON array')
        return [check(item) for item in value]
    return validate


def contract_terms(value):
    return record(contract_id=text, first_tick=integer(1, 1000),
                  last_tick=integer(1, 1000), volume=number(0, 1_000_000))(value)


def contract(value):
    action = value.get('action')
    if action == 'register':
        result = record(**common, action=choice('register'),
                        contracts=list_of(contract_terms))(value)
        if not result['contracts']:
            raise Rejected('expected at least one contract')
        return result
    if action == 'issue':
        result = record(**common, action=choice('issue'), contract_ids=list_of(text))(value)
        if not result['contract_ids']:
            raise Rejected('expected at least one contract id')
        return result
    if action == 'collect':
        return record(**common, action=choice('collect'), voucher_id=text)(value)
    raise Rejected('unknown contract action')


def cover(value):
    return record(**common, action=choice('query'))(value)


def normalize(command, value):
    if not isinstance(value, dict):
        raise Rejected('expected JSON object')
    if command == 'seed':
        return seed(value)
    if command == 'tick':
        return record(**physical, **reg_fields, **odor_fields, reading=reading)(value)
    if command == 'regulate':
        return record(**step, **reg_fields)(value)
    if command == 'odorize':
        return record(**step, **odor_fields, quantity=quantity, source=text)(value)
    if command == 'contract':
        return contract(value)
    if command == 'cover':
        return cover(value)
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
