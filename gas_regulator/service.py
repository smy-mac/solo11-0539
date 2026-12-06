"""Submit immutable event envelopes and commit domain work with their receipts."""
import json

from . import batch_custody, coordinator, custody, odorize, regulate
from .inputs import Rejected, normalize
from .storage import pack, require_schema, scene_row, transaction


def ignore_checkpoint(_):
    pass


def submit(db, command, raw, checkpoint=ignore_checkpoint, *, replay=False):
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
            staging = 1 if payload.get('staging') else 0
            db.execute('INSERT INTO scenes VALUES (?,?,?,?,?,?)',
                       (scene, mode, payload['model_version'], version, next_tick, staging))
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
            try:
                result, next_tick = apply(db, current, command, payload, version, checkpoint,
                                          replay=replay)
            except batch_custody.ReplayReceipt as signal:
                # Audit replay of a pickup: return the committed receipt, write nothing.
                prior_receipt = db.execute(
                    'SELECT receipt FROM requests WHERE scene=? AND event=?', (scene, event)).fetchone()
                return json.loads(prior_receipt[0]) if prior_receipt else signal.receipt
            db.execute('UPDATE scenes SET version=?,next_tick=? WHERE scene=?', (version, next_tick, scene))
        decision = result.get('custody', result.get('batch',
                              result.get('odorize', result.get('regulate', {}))))
        receipt = dict(scene_id=scene, event_id=event, version=version, next_tick=next_tick,
                       status=decision.get('status', decision.get('classification', decision.get('supply', 'SEEDED'))),
                       reasons=decision.get('reasons', []), tick=payload.get('tick'), **result)
        db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?)',
                   (scene, event, version, command, canonical, pack(receipt)))
        checkpoint('before_commit')
    return receipt


def apply(db, current, command, payload, version, checkpoint, *, replay=False):
    scene, mode, next_tick = (current[k] for k in ('scene', 'mode', 'next_tick'))
    tick = payload['tick']
    revision = command == 'custody' and payload['action'] == 'revise'
    if revision:
        if mode not in ('custody', 'joint') or current['staging']:
            raise Rejected('scene has no per-tick custody settlement')
        delivery = custody.revise(db, scene, version, payload)
        checkpoint('after_revision')
        return dict(custody=delivery), next_tick
    if command == 'batch':
        if not current['staging']:
            raise Rejected('batch custody requires a staged joint scene')
        if payload['action'] == 'sign':
            if tick != next_tick:
                raise Rejected('unexpected tick')
            return dict(batch=batch_custody.sign(db, scene, version, payload)), next_tick + 1
        return dict(batch=batch_custody.pickup(db, scene, version, payload, replay=replay)), next_tick + 1
    if mode != ('joint' if command == 'tick' else command):
        raise Rejected('command does not match fixed scene mode')
    if tick != next_tick:
        raise Rejected('unexpected tick')
    if command == 'tick':
        result = coordinator.tick(db, scene, tick, version, payload, checkpoint,
                                  bool(current['staging']))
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
        view = dict(current, events=[json.loads(row[0]) for row in events])
        if current['staging']:
            view['staging'] = [dict(tick=row['tick'], eligible=bool(row['eligible']),
                                    volume=row['volume'], mass=row['mass'],
                                    concentration=row['concentration'],
                                    reasons=json.loads(row['reasons']))
                               for row in db.execute(
                                   'SELECT * FROM staging WHERE scene=? ORDER BY tick', (scene,))]
            view['batch_ledger'] = batch_custody.ledger(db, scene)
            view['totals'] = {key: value for key, value in view['batch_ledger'].items()
                              if key in ('accepted', 'amount')}
        else:
            view['totals'] = custody.totals(db, scene)
        return view
