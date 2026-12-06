"""Submit immutable event envelopes and commit domain work with their receipts."""
import json

from . import contract_cover, coordinator, custody, odorize, regulate
from .inputs import Rejected, normalize
from .storage import pack, require_schema, scene_row, transaction


def ignore_checkpoint(_):
    pass


def submit(db, command, raw, checkpoint=ignore_checkpoint):
    if command in CONTRACT_COMMANDS:
        return submit_contract(db, command, raw, checkpoint)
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
                contract_cover.initialize(db, scene)
            result = dict(mode=mode, model_version=payload['model_version'])
        else:
            current = scene_row(db, scene)
            if expected != current['version']:
                raise Rejected('scene version conflict')
            next_tick = current['next_tick']
            result, next_tick = apply(db, current, command, payload, version, checkpoint)
            if command in ('tick', 'custody'):
                result['cover'] = contract_cover.brief(
                    contract_cover.reconcile(db, scene, version))
            db.execute('UPDATE scenes SET version=?,next_tick=? WHERE scene=?', (version, next_tick, scene))
        decision = result.get('custody', result.get('odorize', result.get('regulate', {})))
        receipt = dict(scene_id=scene, event_id=event, version=version, next_tick=next_tick,
                       status=decision.get('status', decision.get('classification', decision.get('supply', 'SEEDED'))),
                       reasons=decision.get('reasons', []), tick=payload.get('tick'), **result)
        db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?)',
                   (scene, event, version, command, canonical, pack(receipt)))
        checkpoint('before_commit')
    return receipt


CONTRACT_COMMANDS = ('contract', 'cover')


def submit_contract(db, command, raw, checkpoint):
    payload = normalize(command, raw)
    scene, event, expected = (payload[k] for k in ('scene_id', 'event_id', 'expected_version'))
    canonical = pack(payload)
    require_schema(db)
    with transaction(db):
        prior = db.execute('SELECT * FROM contract_requests WHERE scene=? AND request_key=?',
                           (scene, event)).fetchone()
        if prior is not None:
            if (command, canonical) != (prior['command'], prior['payload']):
                raise Rejected('event key conflicts with committed payload')
            return json.loads(prior['receipt'])
        current = scene_row(db, scene)
        if current['mode'] not in ('joint', 'custody'):
            raise Rejected('scene has no custody subsystem')
        if expected != current['version']:
            raise Rejected('scene version conflict')
        version = expected + 1
        if command == 'contract':
            action = payload['action']
            if action == 'register':
                result = contract_cover.register(db, scene, version, payload)
            elif action == 'collect':
                result = contract_cover.collect(db, scene, version, payload)
            else:
                result = contract_cover.issue(db, scene, version, payload)
        else:
            result = dict(contract_cover.snapshot(db, scene))
        if command == 'contract' and payload['action'] == 'issue':
            result['cover'] = contract_cover.brief(
                contract_cover.reconcile(db, scene, version))
        db.execute('UPDATE scenes SET version=? WHERE scene=?', (version, scene))
        receipt = dict(scene_id=scene, event_id=event, version=version, tick=None,
                       next_tick=current['next_tick'],
                       status=result.get('status', 'QUERIED'),
                       reasons=result.get('reasons', []),
                       **{key: value for key, value in result.items()
                          if key not in ('status', 'reasons')})
        db.execute('INSERT INTO contract_requests VALUES (?,?,?,?,?,?)',
                   (scene, event, version, command, canonical, pack(receipt)))
        checkpoint('before_commit')
    return receipt



def apply(db, current, command, payload, version, checkpoint):
    scene, mode, next_tick = (current[k] for k in ('scene', 'mode', 'next_tick'))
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
        result = coordinator.tick(db, scene, tick, version, payload, checkpoint)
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
        contract_events = db.execute('SELECT receipt FROM contract_requests WHERE scene=? ORDER BY rowid',
                                     (scene,))
        return dict(current, totals=custody.totals(db, scene),
                    cover=contract_cover.snapshot(db, scene),
                    events=[json.loads(row[0]) for row in events],
                    contract_events=[json.loads(row[0]) for row in contract_events])
