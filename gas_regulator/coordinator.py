"""Joint physical tick in dependency order, inside the caller's transaction."""
from . import batch_custody, custody, odorize, regulate


def tick(db, scene, number, version, payload, checkpoint, staging):
    regulation = regulate.step(db, scene, number, payload)
    odor = odorize.step(db, scene, number, payload, regulation['quantity'], 'joint')
    checkpoint('after_odor')
    evidence = dict(source='joint', model_version=1, quantity=regulation['quantity'],
                    supply=regulation['supply'], concentration=odor['concentration'])
    if staging:
        # The cell stays isolated: physical evidence is frozen but no per-tick
        # accepted volume or amount is booked before a batch is signed.
        custody.record_evidence(db, scene, number, evidence, joint=True)
        staging_decision = batch_custody.evaluate(
            db, scene, number, version, regulation, odor, payload['reading'])
        return dict(regulate=regulation, odorize=odor, custody=staging_decision)
    delivery = custody.step(db, scene, number, version, payload['reading'], evidence, joint=True)
    return dict(regulate=regulation, odorize=odor, custody=delivery)
