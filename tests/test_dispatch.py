import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction
from pathlib import Path

from gas_regulator import dispatch as dmod
from gas_regulator.audit import dispatch_audit
from gas_regulator.inputs import Rejected, normalize
from gas_regulator.service import show, submit
from gas_regulator.storage import connect, initialize


def reading_for(quantity):
    # Vs = V * (200/100) * (300/300) = 2V, so V = quantity/2 lands exactly on target.
    return dict(volume=str(Fraction(quantity, 2)), pressure=200,
                temperature=300, trusted=True)


def terminal(scene, quantity, version, tick):
    return dict(scene_id=scene, expected_version=version, tick=tick, demand=quantity,
                inlet_pressure=300, ambient_temperature=350, heat=0, reset=False,
                pump=dict(action='hold'), refill=0, reading=reading_for(quantity))


FREEZE_BRANCHES = dict(
    A=dict(inlet_pressure=260, inlet_temperature=299, ambient_temperature=299, heat=0, reset=False),
    B=dict(inlet_pressure=300, inlet_temperature=320, ambient_temperature=320, heat=0, reset=False))
WARM_BRANCHES = dict(
    A=dict(inlet_pressure=300, inlet_temperature=308, ambient_temperature=308, heat=0, reset=False),
    B=dict(inlet_pressure=200, inlet_temperature=320, ambient_temperature=320, heat=0, reset=False))


class DispatchCase(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'dispatch.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)

    def seed(self, hub='hub', terminals=(('t1', 12), ('t2', 8))):
        submit(self.db, 'seed', dict(scene_id=hub, event_id='hub-seed',
                                     expected_version=0, mode='regulate', model_version=1))
        for scene, retained in terminals:
            submit(self.db, 'seed', dict(scene_id=scene, event_id=f'{scene}-seed',
                                         expected_version=0, mode='joint', model_version=1,
                                         inventory=100, retained=retained))

    def test_mix_temperature_single_station_freezes_pair_delivers(self):
        self.seed(terminals=(('t1', 12), ('t2', 8)))
        payload = dict(scene_id='hub', event_id='d1', expected_version=1,
                       policy='coverage', branches=FREEZE_BRANCHES,
                       terminals=[terminal('t1', 6, 1, 1), terminal('t2', 4, 1, 1)])
        receipt = dmod.dispatch(self.db, payload)
        self.assertEqual(receipt['status'], 'DELIVERED')
        self.assertEqual(receipt['selected'], ['t1', 't2'])
        self.assertEqual(receipt['signed_total'], '10')
        self.assertEqual(receipt['outlet_temperature'], '7533/25')
        self.assertEqual(receipt['hub_flows'], {'A': '6', 'B': '4'})
        trials = {tuple(t['group']): t for t in receipt['trials']}
        for single in (('t1',), ('t2',)):
            self.assertFalse(trials[single]['feasible'])
            self.assertEqual(trials[single]['outlet_temperature'], '1471/5')
            self.assertEqual(trials[single]['reasons'][0]['reason'], 'TERMINAL_SUPPLY_SHORT')
        self.assertTrue(trials[('t1', 't2')]['feasible'])
        # Rejected single-station trials leave no frozen branch or odor/custody rows.
        for scene, accepted in (('t1', '6'), ('t2', '4')):
            states = [json.loads(r[0]) for r in self.db.execute(
                'SELECT state FROM branches WHERE scene=?', (scene,))]
            self.assertTrue(all(s['status'] == 'READY' for s in states))
            self.assertEqual(self.db.execute(
                'SELECT COUNT(*) FROM branch_steps WHERE scene=?', (scene,)).fetchone()[0], 2)
            self.assertEqual(show(self.db, scene)['totals']['accepted'], accepted)
        # Receipt links every posted entry.
        entries = dmod.dispatch_entries(self.db, 'd1')
        self.assertEqual([(e['scene'], e['command'], e['accepted']) for e in entries],
                         [('hub', 'regulate', '10'), ('t1', 'tick', '6'), ('t2', 'tick', '4')])
        self.assertEqual(dispatch_audit(self.db, 'd1')['status'], 'VERIFIED')

    def test_all_groups_fail_returns_application_without_advancing_scenes(self):
        self.seed()
        payload = dict(scene_id='hub', event_id='d-fail', expected_version=1,
                       policy='coverage', branches=FREEZE_BRANCHES,
                       terminals=[terminal('t1', 6, 1, 1), terminal('t2', 4, 1, 1)])
        # Untrusted readings make every terminal HELD even when gas is fully supplied.
        for item in payload['terminals']:
            item['reading']['trusted'] = False
        receipt = dmod.dispatch(self.db, payload)
        self.assertEqual(receipt['status'], 'RETURNED')
        self.assertEqual(receipt['signed_total'], '0')
        self.assertIsNone(receipt['outlet_temperature'])
        self.assertTrue(all(not t['feasible'] for t in receipt['trials']))
        # The pair reaches custody but the untrusted reading blocks signing.
        pair = next(t for t in receipt['trials'] if len(t['group']) == 2)
        self.assertTrue(any(r['reason'] == 'TERMINAL_NOT_SIGNED' for r in pair['reasons']))
        self.assertEqual(show(self.db, 'hub')['version'], 1)
        for scene in ('t1', 't2'):
            self.assertEqual(show(self.db, scene)['version'], 1)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM requests WHERE event LIKE 'd-fail%'").fetchone()[0], 0)
        # The original application can be resubmitted under the same envelope and versions.
        fixed = json.loads(json.dumps(payload))
        fixed['event_id'] = 'd-ok'
        for item in fixed['terminals']:
            item['reading']['trusted'] = True
        delivered = dmod.dispatch(self.db, fixed)
        self.assertEqual(delivered['status'], 'DELIVERED')
        # The original (still untrusted) envelope is an idempotent no-op on resend.
        self.assertEqual(dmod.dispatch(self.db, payload), receipt)

    def test_coverage_vs_concentrate_and_follow_up_beat(self):
        def fresh_db():
            directory = self.enterContext(tempfile.TemporaryDirectory())
            db = self.enterContext(closing(connect(Path(directory) / 'x.sqlite')))
            initialize(db)
            submit(db, 'seed', dict(scene_id='hub', event_id='hub-seed', expected_version=0,
                                    mode='regulate', model_version=1))
            for scene, retained in (('t10', 20), ('t6', 9), ('t4', 6)):
                submit(db, 'seed', dict(scene_id=scene, event_id=f'{scene}-seed',
                                        expected_version=0, mode='joint', model_version=1,
                                        inventory=100, retained=retained))
            return db

        application = dict(scene_id='hub', event_id='first', expected_version=1,
                           branches=WARM_BRANCHES,
                           terminals=[terminal('t10', 10, 1, 1),
                                      terminal('t6', 6, 1, 1),
                                      terminal('t4', 4, 1, 1)])
        coverage = dmod.dispatch(fresh_db(), dict(application, policy='coverage'))
        self.assertEqual((coverage['selected'], coverage['signed_total']), (['t6', 't4'], '10'))
        self.assertEqual(coverage['hub_flows'], {'A': '10', 'B': '0'})
        self.assertEqual(coverage['outlet_temperature'], '300')
        concentrate = dmod.dispatch(fresh_db(), dict(application, event_id='first-c',
                                                     policy='concentrate'))
        self.assertEqual((concentrate['selected'], concentrate['signed_total']), (['t10'], '10'))

        # Coverage opened t6: retained 9 is released on 6 Sm3 and 12 mg injected,
        # so the next 8 Sm3 beat has exactly 12 mg and concentration 3/2.
        opened = fresh_db()
        dmod.dispatch(opened, dict(application, policy='coverage'))
        warm = dict(inlet_pressure=300, inlet_temperature=300, ambient_temperature=350,
                    heat=0, reset=False)
        next_tick = dict(scene_id='t6', event_id='t6-beat2', expected_version=2, tick=2,
                         demand=8, branches=dict(A=dict(warm), B=dict(warm)),
                         pump=dict(action='hold'), refill=0, reading=reading_for(8))
        signed = submit(opened, 'tick', next_tick)
        self.assertEqual(signed['custody']['status'], 'ELIGIBLE')
        self.assertEqual(signed['custody']['accepted'], '8')
        self.assertEqual(signed['odorize']['concentration'], '3/2')

        # Concentrate never opened t6: it still holds 9 mg, so 8 Sm3 cannot sign.
        closed = fresh_db()
        dmod.dispatch(closed, dict(application, event_id='first-c', policy='concentrate'))
        blocked = submit(closed, 'tick', dict(next_tick, expected_version=1, tick=1))
        self.assertEqual(blocked['custody']['status'], 'HELD')
        self.assertEqual(blocked['custody']['accepted'], '0')
        self.assertEqual(blocked['odorize']['concentration'], '9/8')
        self.assertEqual(blocked['custody']['reasons'], ['ODOR_LOW'])

    def test_interruption_rolls_back_and_original_application_retries(self):
        self.seed()
        payload = dict(scene_id='hub', event_id='d1', expected_version=1,
                       policy='coverage', branches=FREEZE_BRANCHES,
                       terminals=[terminal('t1', 6, 1, 1), terminal('t2', 4, 1, 1)])
        before = {scene: show(self.db, scene) for scene in ('hub', 't1', 't2')}

        def checkpoint(stage):
            if stage == 'after_terminal_1':
                raise sqlite3.OperationalError('interrupted between terminals')

        with self.assertRaisesRegex(sqlite3.OperationalError, 'interrupted'):
            dmod.dispatch(self.db, payload, checkpoint)
        self.db.close()
        with closing(connect(self.path)) as reopened:
            for scene in ('hub', 't1', 't2'):
                current = show(reopened, scene)
                self.assertEqual((current['version'], current['next_tick'], current['totals']),
                                 (before[scene]['version'], before[scene]['next_tick'],
                                  before[scene]['totals']))
            self.assertEqual(reopened.execute('SELECT COUNT(*) FROM dispatches').fetchone()[0], 0)
            self.assertEqual(reopened.execute(
                "SELECT COUNT(*) FROM requests WHERE event LIKE 'd1%'").fetchone()[0], 0)
            receipt = dmod.dispatch(reopened, payload)
            self.assertEqual(receipt['status'], 'DELIVERED')
            self.assertEqual(dmod.dispatch(reopened, payload), receipt)
            self.assertEqual(dispatch_audit(reopened)['status'], 'VERIFIED')

    def test_idempotency_conflicts_and_hub_version_guard(self):
        self.seed(terminals=(('t10', 20), ('t6', 9), ('t4', 6)))
        application = dict(scene_id='hub', event_id='first', expected_version=1,
                           policy='coverage', branches=WARM_BRANCHES,
                           terminals=[terminal('t10', 10, 1, 1),
                                      terminal('t6', 6, 1, 1),
                                      terminal('t4', 4, 1, 1)])
        receipt = dmod.dispatch(self.db, application)
        self.assertEqual(dmod.dispatch(self.db, application), receipt)
        with self.assertRaisesRegex(Rejected, 'event key conflicts'):
            dmod.dispatch(self.db, dict(application, policy='concentrate'))
        # A new event reusing the already-spent hub version cannot redirect the outflow.
        with self.assertRaisesRegex(Rejected, 'hub scene version conflict'):
            dmod.dispatch(self.db, dict(application, event_id='second'))
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM dispatches WHERE event='second'").fetchone()[0], 0)
        # Stale terminal versions and wrong modes are rejected before any posting.
        bad = dict(application, event_id='third', expected_version=2)
        bad['terminals'][0] = terminal('t10', 10, 1, 1)
        with self.assertRaisesRegex(Rejected, 'version conflict'):
            dmod.dispatch(self.db, bad)
        with self.assertRaisesRegex(Rejected, 'regulate scene'):
            dmod.dispatch(self.db, dict(application, event_id='fourth', scene_id='t10'))

    def test_mix_outside_terminal_domain_marks_group_infeasible(self):
        self.seed()
        # Heating drives the single branch mix above the 350 K terminal inlet ceiling.
        hot = dict(A=dict(inlet_pressure=400, inlet_temperature=350, ambient_temperature=250,
                          heat=40, reset=False),
                   B=dict(inlet_pressure=200, inlet_temperature=320, ambient_temperature=320,
                          heat=0, reset=False))
        payload = dict(scene_id='hub', event_id='hot', expected_version=1,
                       policy='coverage', branches=hot,
                       terminals=[terminal('t1', 6, 1, 1), terminal('t2', 4, 1, 1)])
        receipt = dmod.dispatch(self.db, payload)
        self.assertEqual(receipt['status'], 'RETURNED')
        self.assertTrue(all(
            any(r.get('reason') == 'MIX_TEMPERATURE_OUT_OF_RANGE'
                for r in trial['reasons'])
            for trial in receipt['trials']
            if trial['outlet_temperature'] is not None
            and not (Fraction(250) <= Fraction(trial['outlet_temperature']) <= Fraction(350))))
        self.assertEqual(show(self.db, 'hub')['version'], 1)

    def test_dispatch_contract_validation(self):
        with self.assertRaises(Rejected):
            normalize('dispatch', dict(scene_id='hub', event_id='x', expected_version=1,
                                       policy='coverage', branches=FREEZE_BRANCHES,
                                       terminals=[terminal('t1', 6, 1, 1)]))
        duplicate = [terminal('t1', 6, 1, 1), terminal('t1', 4, 1, 1)]
        with self.assertRaisesRegex(Rejected, 'distinct'):
            normalize('dispatch', dict(scene_id='hub', event_id='x', expected_version=1,
                                       policy='coverage', branches=FREEZE_BRANCHES,
                                       terminals=duplicate))
        with self.assertRaises(Rejected):
            normalize('dispatch', dict(scene_id='hub', event_id='x', expected_version=1,
                                       policy='coverage', branches=FREEZE_BRANCHES,
                                       terminals=[terminal('t1', 0, 1, 1),
                                                  terminal('t2', 4, 1, 1)]))


if __name__ == '__main__':
    unittest.main()
