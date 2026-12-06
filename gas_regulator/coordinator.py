"""Joint physical tick in dependency order, inside the caller's transaction."""
from . import custody, odorize, regulate


def tick(db, scene, number, version, payload, checkpoint, draw=None):
    regulation = regulate.step(db, scene, number, payload)
    odor = odorize.step(db, scene, number, payload, regulation['quantity'], 'joint', draw=draw)
    checkpoint('after_odor')
    evidence = dict(source='joint', model_version=1, quantity=regulation['quantity'],
                    supply=regulation['supply'], concentration=odor['concentration'])
    delivery = custody.step(db, scene, number, version, payload['reading'], evidence, joint=True)
    return dict(regulate=regulation, odorize=odor, custody=delivery)
