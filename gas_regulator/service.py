"""Submit immutable event envelopes and commit domain work with their receipts."""
import json

from . import coordinator, custody, dose_schedule, odorize, regulate
from .inputs import Rejected, normalize
from .storage import pack, require_schema, scene_row, transaction


def ignore_checkpoint(_):
    pass


def submit(db, command, raw, checkpoint=ignore_checkpoint):
    payload = normalize(command, raw)
    scene, event, expected = (payload[k] for k in ('scene_id', 'event_id', 'expected_version'))
    canonical = pack(payload)
    require_schema(db)
    with transaction(db):
        prior = db.execute('SELECT * FROM requests WHERE scene=? AND event=?', (scene, event)).fetchone()
        if prior is not None:
            if (command, canonical) != (prior['command'], prior['payload']):
                raise Rejected('event key conflicts with committed payload')
            return json.loads(prior['receipt'])
        version = expected + 1
        if command == 'seed':
            if expected or db.execute('SELECT 1 FROM scenes WHERE scene=?', (scene,)).fetchone():
                raise Rejected('seed requires a new scene and expected version 0')
            next_tick = 1
            mode = payload['mode']
            db.execute('INSERT INTO scenes VALUES (?,?,?,?,?)', (scene, mode, payload['model_version'], version, next_tick))
            if mode in ('joint', 'regulate'):
                regulate.initialize(db, scene)
            if mode in ('joint', 'odorize'):
                odorize.initialize(db, scene, payload)
            if mode in ('joint', 'custody'):
                custody.initialize(db, scene)
            result = dict(mode=mode, model_version=payload['model_version'])
        else:
            current = scene_row(db, scene)
            if expected != current['version']:
                raise Rejected('scene version conflict')
            next_tick = current['next_tick']
            result, next_tick = apply(db, current, command, payload, version, checkpoint)
            db.execute('UPDATE scenes SET version=?,next_tick=? WHERE scene=?', (version, next_tick, scene))
        decision = result.get('custody', result.get('odorize', result.get('regulate', result.get('order', {}))))
        receipt = dict(scene_id=scene, event_id=event, version=version, next_tick=next_tick,
                       status=decision.get('status', decision.get('classification', decision.get('supply', 'SEEDED'))),
                       reasons=decision.get('reasons', []), tick=payload.get('tick'), **result)
        db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?)',
                   (scene, event, version, command, canonical, pack(receipt)))
        checkpoint('before_commit')
    return receipt


def apply(db, current, command, payload, version, checkpoint):
    scene, mode, next_tick = (current[k] for k in ('scene', 'mode', 'next_tick'))
    if command in ('book', 'extend'):
        if mode != 'joint':
            raise Rejected('orders require a joint scene')
        booking = dose_schedule.book if command == 'book' else dose_schedule.extend
        return booking(db, scene, payload, next_tick), next_tick
    tick = payload['tick']
    revision = command == 'custody' and payload['action'] == 'revise'
    if revision:
        if mode not in ('custody', 'joint'):
            raise Rejected('scene has no custody subsystem')
        delivery = custody.revise(db, scene, version, payload)
        checkpoint('after_revision')
        return dict(custody=delivery), next_tick
    if mode != ('joint' if command == 'tick' else command):
        raise Rejected('command does not match fixed scene mode')
    if tick != next_tick:
        raise Rejected('unexpected tick')
    if command == 'tick':
        planned = dose_schedule.prepare(db, scene, tick, payload)
        result = coordinator.tick(db, scene, tick, version, payload, checkpoint,
                                  draw=None if planned is None else planned[0])
        if planned is not None:
            result['order'] = dose_schedule.commit(db, scene, planned)
    elif command == 'regulate':
        result = dict(regulate=regulate.step(db, scene, tick, payload))
    elif command == 'odorize':
        result = dict(odorize=odorize.step(db, scene, tick, payload, payload['quantity'], payload['source']))
    else:
        evidence = {k: payload[k] for k in ('quantity', 'supply', 'source', 'concentration')}
        evidence['model_version'] = current['model_version']
        result = dict(custody=custody.step(db, scene, tick, version, payload['reading'], evidence))
    return result, next_tick + 1


def show(db, scene):
    require_schema(db)
    with transaction(db, write=False):
        current = dict(scene_row(db, scene))
        events = db.execute('SELECT receipt FROM requests WHERE scene=? ORDER BY version', (scene,))
        result = dict(current, totals=custody.totals(db, scene),
                      events=[json.loads(row[0]) for row in events])
        order = dose_schedule.current(db, scene)
        if order is not None:
            result['order'] = order
        return result
