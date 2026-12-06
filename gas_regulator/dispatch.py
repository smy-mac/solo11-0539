"""Split-delivery dispatch: one regulator hub feeds a chosen group of joint terminals.

The hub is an independent ``regulate`` scene; every candidate terminal is a
``joint`` scene on its own current version and next tick.  Every non-empty
terminal group is tried on a throwaway in-memory copy of the ledger, so a group
that cannot be fully signed leaves no lock, odor draw or custody entry behind;
all trials, feasible or not, are reported on the receipt so the instructor can
see why each group lost.  Only the winning group under the configured policy is
posted to the real ledger, inside one ``BEGIN IMMEDIATE`` transaction.
"""
import json
from contextlib import closing
from itertools import combinations
from fractions import Fraction as F

from . import coordinator, regulate, service
from .inputs import Rejected, normalize
from .storage import connect, initialize, pack, scene_row, transaction

DOMAIN_TABLES = ('scenes', 'branches', 'regulation', 'branch_steps', 'pumps',
                 'retention', 'odor_steps', 'meters', 'delivery_evidence',
                 'readings', 'qualifications', 'adjustments')


def _stage_copy(db):
    """An in-memory copy of the domain tables for trial groups."""
    stage = connect(':memory:')
    initialize(stage)
    for table in DOMAIN_TABLES:
        rows = db.execute(f'SELECT * FROM {table}').fetchall()
        if rows:
            placeholders = ','.join('?' for _ in rows[0].keys())
            stage.executemany(f'INSERT INTO {table} VALUES ({placeholders})',
                              [tuple(row) for row in rows])
    return stage


def _hub_payload(event, tick, expected, demand, branches):
    return dict(event_id=event, expected_version=expected, tick=tick,
                action='step', demand=str(demand), branches=branches)


def _terminal_payload(terminal, event, mix_temperature):
    conditions = dict(inlet_pressure=terminal['inlet_pressure'],
                      inlet_temperature=mix_temperature,
                      ambient_temperature=terminal['ambient_temperature'],
                      heat=terminal['heat'], reset=terminal['reset'])
    return dict(scene_id=terminal['scene_id'], event_id=event,
                expected_version=terminal['expected_version'], tick=terminal['tick'],
                demand=terminal['demand'],
                branches=dict(A=dict(conditions), B=dict(conditions)),
                pump=terminal['pump'], refill=terminal['refill'],
                reading=terminal['reading'])


def _ordered_groups(count, policy):
    """All non-empty groups, policy ordering first. Selection still ranks by
    signed total, so every rejected group is visible in the receipt trials."""
    groups = [combo for size in range(1, count + 1)
              for combo in combinations(range(count), size)]
    if policy == 'coverage':
        groups.sort(key=lambda combo: (-len(combo), combo))
    else:
        groups.sort(key=lambda combo: (len(combo), combo))
    return groups


def _rank_key(indices, terminals, policy):
    total = sum((F(terminals[i]['demand']) for i in indices), F(0))
    if policy == 'coverage':
        return -len(indices), -total, indices
    return -total, len(indices), indices


def _simulate(stage, hub, terminals, indices, mix_holder):
    """Run one trial group on the staging copy. Returns (ok, reasons)."""
    demand = sum((F(terminals[i]['demand']) for i in indices), F(0))
    if demand > 20:
        return False, [dict(stage='hub', reason='DEMAND_ABOVE_20')]
    payload = _hub_payload('trial-hub', hub['next_tick'], hub['version'], demand,
                           hub['branches'])
    regulation = regulate.step(stage, hub['scene'], hub['next_tick'], payload)
    if regulation['quantity'] != '0':
        mix_holder['temperature'] = regulation['outlet_temperature']
    if regulation['supply'] != 'FULL':
        return False, [dict(stage='hub', reason='HUB_SUPPLY_SHORT',
                            unmet=regulation['unmet'])]
    reasons = []
    for ordinal, i in enumerate(indices):
        terminal = terminals[i]
        # The mixed hub temperature becomes each terminal's inlet temperature;
        # a mix outside the branch input domain [250,350] K cannot be applied.
        mix_value = F(regulation['outlet_temperature'])
        if not F(250) <= mix_value <= F(350):
            reasons.append(dict(scene_id=terminal['scene_id'], stage='regulate',
                                reason='MIX_TEMPERATURE_OUT_OF_RANGE',
                                outlet_temperature=regulation['outlet_temperature']))
            continue
        payload = _terminal_payload(terminal, f'trial-terminal-{ordinal}',
                                    regulation['outlet_temperature'])
        result = coordinator.tick(stage, terminal['scene_id'], terminal['tick'],
                                  terminal['expected_version'] + 1, payload,
                                  lambda _: None)
        custody = result['custody']
        if result['regulate']['supply'] != 'FULL':
            reasons.append(dict(scene_id=terminal['scene_id'], stage='regulate',
                                reason='TERMINAL_SUPPLY_SHORT'))
        elif custody['status'] != 'ELIGIBLE' or F(custody['accepted']) != F(terminal['demand']):
            reasons.append(dict(scene_id=terminal['scene_id'], stage='custody',
                                reason='TERMINAL_NOT_SIGNED', status=custody['status'],
                                custody_reasons=custody['reasons']))
    return not reasons, reasons


def _post(db, current, command, event_id, payload, checkpoint):
    """Mirror service.submit's inner event posting without opening a transaction."""
    version = payload['expected_version'] + 1
    result, next_tick = service.apply(db, current, command, payload, version, checkpoint)
    decision = result.get('custody', result.get('odorize', result.get('regulate', {})))
    receipt = dict(scene_id=current['scene'], event_id=event_id, version=version,
                   next_tick=next_tick,
                   status=decision.get('status', decision.get('classification',
                                                             decision.get('supply', 'SEEDED'))),
                   reasons=decision.get('reasons', []), tick=payload.get('tick'), **result)
    db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?)',
               (current['scene'], event_id, version, command, pack(payload), pack(receipt)))
    db.execute('UPDATE scenes SET version=?,next_tick=? WHERE scene=?',
               (version, next_tick, current['scene']))
    return receipt


def _validate(db, payload):
    hub_id = payload['scene_id']
    hub_row = scene_row(db, hub_id)
    if hub_row['mode'] != 'regulate':
        raise Rejected('dispatch hub must be an independent regulate scene')
    if payload['expected_version'] != hub_row['version']:
        raise Rejected('hub scene version conflict')
    terminals = payload['terminals']
    ids = [item['scene_id'] for item in terminals]
    if hub_id in ids:
        raise Rejected('hub cannot also be a terminal')
    if len(set(ids)) != len(terminals):
        raise Rejected('terminal scenes must be distinct')
    for item in terminals:
        row = scene_row(db, item['scene_id'])
        if row['mode'] != 'joint':
            raise Rejected('dispatch terminal must be a joint scene')
        if item['expected_version'] != row['version']:
            raise Rejected(f"terminal {item['scene_id']} version conflict")
        if item['tick'] != row['next_tick']:
            raise Rejected(f"terminal {item['scene_id']} tick conflict")
        event = f"{payload['event_id']}:terminal:{item['scene_id']}"
        if db.execute('SELECT 1 FROM requests WHERE scene=? AND event=?',
                      (item['scene_id'], event)).fetchone():
            raise Rejected(f"terminal event key {event} already used")
    return hub_row


def dispatch(db, raw, checkpoint=lambda _: None):
    payload = normalize('dispatch', raw)
    event = payload['event_id']
    canonical = pack(payload)
    with transaction(db):
        prior = db.execute('SELECT * FROM dispatches WHERE event=?', (event,)).fetchone()
        if prior is not None:
            # Idempotency precedes version checks: a returned application stays
            # resubmittable under its original envelope and versions.
            if prior['payload'] != canonical:
                raise Rejected('dispatch event key conflicts with committed payload')
            return json.loads(prior['receipt'])
        hub_row = _validate(db, payload)
        hub = dict(scene=hub_row['scene'], version=hub_row['version'],
                   next_tick=hub_row['next_tick'], branches=payload['branches'])
        terminals = payload['terminals']
        tried = []
        feasible = []
        mixes = {}
        for indices in _ordered_groups(len(terminals), payload['policy']):
            with closing(_stage_copy(db)) as stage:
                mix_holder = {}
                ok, reasons = _simulate(stage, hub, terminals, indices, mix_holder)
            group = [terminals[i]['scene_id'] for i in indices]
            total = str(sum((F(terminals[i]['demand']) for i in indices), F(0)))
            tried.append(dict(group=group, total_demand=total, feasible=ok,
                              reasons=reasons,
                              outlet_temperature=mix_holder.get('temperature')))
            mixes[tuple(group)] = mix_holder.get('temperature')
            if ok:
                feasible.append(indices)
            checkpoint('after_trial')
        if not feasible:
            chosen = None
            chosen_mix = None
        else:
            chosen = min(feasible,
                         key=lambda combo: _rank_key(combo, terminals, payload['policy']))
            chosen_mix = mixes[tuple(terminals[i]['scene_id'] for i in chosen)]
        if chosen is None:
            receipt = dict(event_id=event, hub_scene=hub['scene'], status='RETURNED',
                           policy=payload['policy'], hub_version=hub['version'],
                           hub_next_tick=hub['next_tick'], selected=[],
                           signed_total='0', outlet_temperature=None,
                           terminal_receipts=[], trials=tried)
            db.execute('INSERT INTO dispatches VALUES (?,?,?,?,?,?,?)',
                       (event, hub['scene'], 'RETURNED', payload['policy'],
                        hub['version'], canonical, pack(receipt)))
            checkpoint('before_commit')
            return receipt
        hub_event = f'{event}:hub'
        demand = sum((F(terminals[i]['demand']) for i in chosen), F(0))
        if not F(250) <= F(chosen_mix) <= F(350):
            raise Rejected('mixed hub temperature outside terminal inlet domain')
        hub_receipt = _post(db, hub_row, 'regulate', hub_event,
                            _hub_payload(hub_event, hub['next_tick'], hub['version'],
                                         demand, payload['branches']), checkpoint)
        checkpoint('after_hub')
        entries = [dict(ordinal=0, scene=hub['scene'], scene_event=hub_event,
                        command='regulate', version=hub_receipt['version'],
                        tick=hub_receipt['tick'],
                        accepted=hub_receipt['regulate']['quantity'])]
        terminal_receipts = []
        for ordinal, i in enumerate(chosen, 1):
            terminal = terminals[i]
            current = scene_row(db, terminal['scene_id'])
            terminal_event = f"{event}:terminal:{terminal['scene_id']}"
            receipt = _post(db, current, 'tick', terminal_event,
                            _terminal_payload(terminal, terminal_event, chosen_mix),
                            checkpoint)
            checkpoint(f'after_terminal_{ordinal}')
            entries.append(dict(ordinal=ordinal, scene=terminal['scene_id'],
                                scene_event=terminal_event, command='tick',
                                version=receipt['version'], tick=receipt['tick'],
                                accepted=receipt['custody']['accepted']))
            terminal_receipts.append(dict(scene_id=terminal['scene_id'],
                                          event_id=terminal_event,
                                          version=receipt['version'],
                                          next_tick=receipt['next_tick'],
                                          accepted=receipt['custody']['accepted'],
                                          amount=receipt['custody']['amount'],
                                          status=receipt['status'],
                                          reasons=receipt['reasons']))
        signed = str(sum((F(item['accepted']) for item in entries[1:]), F(0)))
        receipt = dict(event_id=event, hub_scene=hub['scene'], status='DELIVERED',
                       policy=payload['policy'], hub_version=hub_receipt['version'],
                       hub_next_tick=hub_receipt['next_tick'],
                       outlet_temperature=chosen_mix,
                       hub_flows={name: hub_receipt['regulate']['branches'][name]['flow']
                                  for name in ('A', 'B')},
                       selected=[terminals[i]['scene_id'] for i in chosen],
                       signed_total=signed, terminal_receipts=terminal_receipts,
                       trials=tried)
        db.execute('INSERT INTO dispatches VALUES (?,?,?,?,?,?,?)',
                   (event, hub['scene'], 'DELIVERED', payload['policy'],
                    hub_receipt['version'], canonical, pack(receipt)))
        db.executemany(
            'INSERT INTO dispatch_entries (event,ordinal,scene,scene_event,command,version,tick,accepted)'
            ' VALUES (?,?,?,?,?,?,?,?)',
            [(event, item['ordinal'], item['scene'], item['scene_event'],
              item['command'], item['version'], item['tick'], item['accepted'])
             for item in entries])
        checkpoint('before_commit')
    return receipt


def dispatch_receipt(db, event):
    with transaction(db, write=False):
        row = db.execute('SELECT receipt FROM dispatches WHERE event=?', (event,)).fetchone()
        if row is None:
            raise Rejected('unknown dispatch event')
        return json.loads(row[0])


def dispatch_entries(db, event):
    with transaction(db, write=False):
        rows = db.execute('SELECT * FROM dispatch_entries WHERE event=? ORDER BY ordinal',
                          (event,))
        return [dict(row) for row in rows]
