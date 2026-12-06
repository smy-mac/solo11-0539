"""Replay source events into a fresh database and compare all visible ledgers."""
import json
from contextlib import closing

from . import custody
from .inputs import Rejected
from .service import submit
from .storage import connect, initialize, require_schema, scene_row, transaction


PHYSICAL = {'regulation': 'tick', 'branch_steps': 'tick,branch', 'odor_steps': 'tick',
            'delivery_evidence': 'tick'}
READINGS = ('readings', 'qualifications', 'adjustments')
CURRENT = {'scenes': 'scene', 'branches': 'branch', 'meters': 'scene',
           'pumps': 'scene', 'retention': 'scene'}
DISPATCH_TABLES = {'dispatches': 'event', 'dispatch_entries': 'event,ordinal'}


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
                receipts.append(submit(replay, event['command'], json.loads(event['payload'])))
            except (ValueError, TypeError) as exc:
                return dict(report, status='MISMATCH', first_difference=dict(field=f'requests[{index}].payload', actual=str(exc)))
        next_tick = receipts[-1]['next_tick']
        current = revision == source['version']
        tables = [*PHYSICAL, *READINGS, 'requests', 'meters']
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
                    deliveries=[dict(tick=r['tick'], **r['custody']) for r in receipts if 'custody' in r])


def _dispatch_rows(db, table):
    order = DISPATCH_TABLES[table]
    rows = db.execute(f'SELECT * FROM {table} ORDER BY {order}').fetchall()
    return unpack([dict(row) for row in rows])


def dispatch_audit(db, event=None):
    """Replay events in causal order and reconcile dispatch receipts and entries."""
    from . import dispatch
    require_schema(db)
    with transaction(db, write=False), closing(connect(':memory:')) as replay:
        initialize(replay)
        owned = {row['scene_event']: row['event']
                 for row in db.execute('SELECT event, scene_event FROM dispatch_entries')}
        standalone = [row for row in db.execute('SELECT * FROM requests ORDER BY scene,version')
                      if row['event'] not in owned]
        dispatches = db.execute('SELECT * FROM dispatches ORDER BY event').fetchall()
        ordered = [('request', row, db.execute(
            'SELECT MIN(version) AS v FROM requests WHERE scene=? AND event=?',
            (row['scene'], row['event'])).fetchone()['v']) for row in standalone]
        for row in dispatches:
            version = db.execute('SELECT MIN(version) FROM dispatch_entries WHERE event=?',
                                 (row['event'],)).fetchone()[0]
            ordered.append(('dispatch', row, version))
        ordered.sort(key=lambda item: (item[2], item[0]))
        for kind, row, _ in ordered:
            try:
                if kind == 'request':
                    submit(replay, row['command'], json.loads(row['payload']))
                else:
                    dispatch.dispatch(replay, json.loads(row['payload']))
            except (ValueError, TypeError) as exc:
                field = f'{kind}s.{row["event"]}'
                return dict(status='MISMATCH',
                            first_difference=dict(field=field, actual=str(exc)))
        for row in standalone:
            expected = replay.execute('SELECT receipt FROM requests WHERE scene=? AND event=?',
                                      (row['scene'], row['event'])).fetchone()[0]
            mismatch = difference(json.loads(expected), json.loads(row['receipt']),
                                  f'requests.{row["scene"]}/{row["event"]}')
            if mismatch:
                return dict(status='MISMATCH', first_difference=mismatch)
        for row in dispatches:
            replayed = replay.execute('SELECT receipt FROM dispatches WHERE event=?',
                                      (row['event'],)).fetchone()[0]
            mismatch = difference(json.loads(replayed), json.loads(row['receipt']),
                                  f'dispatches.{row["event"]}')
            if mismatch:
                return dict(status='MISMATCH', first_difference=mismatch)
        report = dict(status='VERIFIED',
                      scenes=len({row['scene'] for row in
                                  db.execute('SELECT DISTINCT scene FROM requests')}))
        for table in DISPATCH_TABLES:
            expected, actual = _dispatch_rows(replay, table), _dispatch_rows(db, table)
            mismatch = difference(expected, actual, table)
            if mismatch:
                return dict(status='MISMATCH', first_difference=mismatch)
        for scene in {row['scene'] for row in db.execute('SELECT DISTINCT scene FROM requests')}:
            source = scene_row(db, scene)
            replayed = scene_row(replay, scene)
            for field in ('version', 'next_tick', 'mode', 'model_version'):
                mismatch = difference(replayed[field], source[field], f'scenes.{scene}.{field}')
                if mismatch:
                    return dict(status='MISMATCH', first_difference=mismatch)
        if event is not None:
            row = db.execute('SELECT receipt FROM dispatches WHERE event=?', (event,)).fetchone()
            if row is None:
                raise Rejected('unknown dispatch event')
            report['event'] = event
            report['receipt'] = json.loads(row[0])
        return report
