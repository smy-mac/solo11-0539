"""Joint physical tick in dependency order, inside the caller's transaction."""
from . import custody, header, odorize, regulate


def tick(db, scene, number, version, payload, checkpoint):
    use_header = (header.is_header_scene(db, scene)
                  or payload.get('header_witness') is not None
                  or payload.get('header_settle') is not None)
    if use_header:
        regulation = header.apply_tick(db, scene, number, payload)
        header_pressure = regulation['outlet_pressure']
    else:
        regulation = regulate.step(db, scene, number, payload)
        header_pressure = None
    odor = odorize.step(db, scene, number, payload, regulation['quantity'], 'joint')
    checkpoint('after_odor')
    evidence = dict(source='joint', model_version=1, quantity=regulation['quantity'],
                    supply=regulation['supply'], concentration=odor['concentration'])
    if header_pressure is not None:
        evidence['topology'] = 'header'
        evidence['header_pressure'] = header_pressure
    delivery = custody.step(db, scene, number, version, payload['reading'], evidence, joint=True)
    return dict(regulate=regulation, odorize=odor, custody=delivery)
