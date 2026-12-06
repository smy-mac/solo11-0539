"""Replay source events into a fresh database and compare all visible ledgers."""
import json
from contextlib import closing

from . import batch_custody, custody
from .inputs import Rejected
from .service import submit
from .storage import connect, initialize, require_schema, scene_row, transaction


PHYSICAL = {'regulation': 'tick', 'branch_steps': 'tick,branch', 'odor_steps': 'tick',
            'delivery_evidence': 'tick'}
VERSIONED = {'staging': ('tick', 'version'), 'batches': ('batch_no', 'version'),
             'batch_members': ('batch_no,tick', None), 'pickups': ('batch_no', 'version')}
READINGS = ('readings', 'qualifications', 'adjustments')
CURRENT = {'scenes': 'scene', 'branches': 'branch', 'meters': 'scene',
           'pumps': 'scene', 'retention': 'scene'}


def entries(db, table, scene, revision, next_tick, current):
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
    elif table in VERSIONED:
        order, version_column = VERSIONED[table]
        if version_column is not None:
            condition = 'AND version<=?'
            args.append(revision)
        elif table == 'batch_members':
            condition = '''AND EXISTS (SELECT 1 FROM batches b WHERE b.scene=batch_members.scene
                AND b.batch_no=batch_members.batch_no AND b.version<=?)'''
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
        events = entries(db, 'requests', scene, revision, 0, False)
        report = dict(scene_id=scene, revision=revision)
        if len(events) != revision:
            return dict(report, status='MISMATCH', first_difference=dict(field='requests.count', expected=revision, actual=len(events)))
        receipts = []
        for index, event in enumerate(events, 1):
            try:
                receipts.append(submit(replay, event['command'], json.loads(event['payload']),
                                       replay=True))
            except (ValueError, TypeError) as exc:
                return dict(report, status='MISMATCH', first_difference=dict(field=f'requests[{index}].payload', actual=str(exc)))
        next_tick = receipts[-1]['next_tick']
        current = revision == source['version']
        tables = [*PHYSICAL, *VERSIONED, *READINGS, 'requests', 'meters']
        if current:
            tables += [table for table in CURRENT if table != 'meters']
        else:
            expected_scene = scene_row(replay, scene)
            for field in ('mode', 'model_version', 'staging'):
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
        if source['staging']:
            ledger = batch_custody.ledger(replay, scene)
            totals = {key: ledger[key] for key in ('accepted', 'amount')}
        else:
            totals = custody.totals(replay, scene)
        return dict(report, status='VERIFIED', next_tick=next_tick, totals=totals,
                    deliveries=[dict(tick=r['tick'], **r['custody']) for r in receipts if 'custody' in r])
