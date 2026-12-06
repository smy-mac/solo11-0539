"""Replay source events into a fresh database and compare all visible ledgers."""
import json
from contextlib import closing

from . import contract_cover, custody
from .inputs import Rejected
from .service import submit
from .storage import connect, initialize, require_schema, scene_row, transaction


PHYSICAL = {'regulation': 'tick', 'branch_steps': 'tick,branch', 'odor_steps': 'tick',
            'delivery_evidence': 'tick'}
READINGS = ('readings', 'qualifications', 'adjustments')
CURRENT = {'scenes': 'scene', 'branches': 'branch', 'meters': 'scene',
           'pumps': 'scene', 'retention': 'scene'}
CONTRACT_TABLES = ('contracts', 'vouchers', 'voucher_states')


def contract_rows(db, table, scene, revision):
    if table == 'contracts':
        rows = db.execute('''SELECT scene,contract_id,first_tick,last_tick,volume,
            registered_version, CASE WHEN issued_version<=? THEN issued_version END AS issued_version,
            CASE WHEN issued_version<=? THEN voucher_id END AS voucher_id
            FROM contracts WHERE scene=? AND registered_version<=? ORDER BY rowid''',
            (revision, revision, scene, revision))
    elif table == 'vouchers':
        rows = db.execute('''SELECT scene,voucher_id,contract_id,volume,issued_version,
            CASE WHEN collected_version<=? THEN collected_version END AS collected_version
            FROM vouchers WHERE scene=? AND issued_version<=? ORDER BY rowid''',
            (revision, scene, revision))
    else:
        rows = db.execute(f'SELECT * FROM {table} WHERE scene=? AND version<=? ORDER BY version',
                          (scene, revision))
    return [dict(row) for row in rows]


def entries(db, table, scene, revision, next_tick, current):
    if table in CONTRACT_TABLES:
        return contract_rows(db, table, scene, revision)
    condition = ''
    args = [scene]
    if table == 'requests':
        condition, order = 'AND version<=?', 'version'
        args.append(revision)
    elif table in PHYSICAL:
        order = PHYSICAL[table]
        if not current:
            condition = 'AND tick<?'
            args.append(next_tick)
    elif table == 'contract_requests':
        order, condition = 'version', 'AND version<=?'
        args.append(revision)
    elif table in READINGS:
        order = 'tick,reading_revision'
        if not current:
            condition = f'''AND EXISTS (SELECT 1 FROM readings r WHERE r.scene={table}.scene
                AND r.tick={table}.tick AND r.reading_revision={table}.reading_revision AND r.version<=?)'''
            args.append(revision)
    else:
        order = CURRENT[table]
    rows = db.execute(f'SELECT * FROM {table} WHERE scene=? {condition} ORDER BY {order}', args)
    return [dict(row) for row in rows]


def difference(expected, actual, path):
    if isinstance(expected, dict) and isinstance(actual, dict) and expected.keys() == actual.keys():
        for key in expected:
            mismatch = difference(expected[key], actual[key], f'{path}.{key}')
            if mismatch:
                return mismatch
    elif isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        for index, (left, right) in enumerate(zip(expected, actual)):
            mismatch = difference(left, right, f'{path}[{index}]')
            if mismatch:
                return mismatch
    elif type(expected) is not type(actual) or expected != actual:
        return dict(field=path, expected=expected, actual=actual)
    return None


def unpack(rows):
    for row in rows:
        for key in ('config', 'state', 'data', 'raw', 'payload', 'receipt'):
            if key in row:
                try:
                    row[key] = json.loads(row[key])
                except ValueError:
                    pass
    return rows


def audit(db, scene, revision):
    require_schema(db)
    with transaction(db, write=False), closing(connect(':memory:')) as replay:
        source = scene_row(db, scene)
        if not 1 <= revision <= source['version']:
            raise Rejected('unknown scene revision')
        initialize(replay)
        events = [dict(row) for row in db.execute(
            '''SELECT version, command, payload FROM requests WHERE scene=? AND version<=?
               UNION ALL
               SELECT version, command, payload FROM contract_requests
               WHERE scene=? AND version<=? ORDER BY version''',
            (scene, revision, scene, revision))]
        report = dict(scene_id=scene, revision=revision)
        if len(events) != revision:
            return dict(report, status='MISMATCH', first_difference=dict(field='requests.count', expected=revision, actual=len(events)))
        receipts = []
        for index, event in enumerate(events, 1):
            try:
                receipts.append(submit(replay, event['command'], json.loads(event['payload'])))
            except (ValueError, TypeError) as exc:
                return dict(report, status='MISMATCH', first_difference=dict(field=f'requests[{index}].payload', actual=str(exc)))
        next_tick = receipts[-1]['next_tick']
        current = revision == source['version']
        tables = [*PHYSICAL, *READINGS, 'requests', 'contract_requests', 'meters', *CONTRACT_TABLES]
        if current:
            tables += [table for table in CURRENT if table != 'meters']
        else:
            expected_scene = scene_row(replay, scene)
            for field in ('mode', 'model_version'):
                mismatch = difference(expected_scene[field], source[field], f'scenes.{field}')
                if mismatch:
                    return dict(report, status='MISMATCH', first_difference=mismatch)
            tables.append('branches')
        for table in tables:
            expected = unpack(entries(replay, table, scene, revision, next_tick, current))
            actual = unpack(entries(db, table, scene, revision, next_tick, current))
            if table == 'branches' and not current:
                for row in expected + actual:
                    row.pop('state')
            mismatch = difference(expected, actual, table)
            if mismatch:
                return dict(report, status='MISMATCH', first_difference=mismatch)
        return dict(report, status='VERIFIED', next_tick=next_tick, totals=custody.totals(replay, scene),
                    cover=contract_cover.snapshot(replay, scene),
                    deliveries=[dict(tick=r['tick'], **r['custody']) for r in receipts if 'custody' in r])
