"""Staging, batch sign-off and pickup drills on local SQLite."""
import json
import unittest
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path
import tempfile

from gas_regulator import batch_custody
from gas_regulator.audit import audit
from gas_regulator.demo import FIXTURES, run_case
from gas_regulator.inputs import Rejected, load
from gas_regulator.service import show, submit
from gas_regulator.storage import connect, initialize


BRANCHES = {name: dict(inlet_pressure=300, inlet_temperature=310, ambient_temperature=290,
                       heat=0, reset=False) for name in ('A', 'B')}
COLD = {name: dict(inlet_pressure=200, inlet_temperature=310, ambient_temperature=290,
                   heat=0, reset=False) for name in ('A', 'B')}
PUMP = dict(action='hold')


def meter(volume, *, trusted=True):
    return dict(volume=str(volume), pressure=200, temperature=300, trusted=trusted)


class StagedDrill(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'ledger.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)

    def seed(self, scene='s', *, staging=True):
        submit(self.db, 'seed', dict(scene_id=scene, event_id='seed', expected_version=0,
                                     mode='joint', model_version=1, inventory=100, retained=20,
                                     staging=staging))

    def tick(self, scene, number, demand, *, reading=Ellipsis, branches=None, event=None):
        if reading is Ellipsis:
            reading = meter(F(demand) / 2)
        return submit(self.db, 'tick', dict(
            scene_id=scene, event_id=event or f't{number}', expected_version=number,
            tick=number, demand=demand, branches=branches or BRANCHES, pump=PUMP, refill=0,
            reading=reading))

    def three_cells(self, scene='s'):
        self.seed(scene)
        receipts = [self.tick(scene, 1, 10), self.tick(scene, 2, 15), self.tick(scene, 3, 12)]
        return receipts

    def test_demo_case_verifies_and_reruns_deterministically(self):
        case = run_case(self.db, 'staging-batch')
        self.assertEqual(case['status'], 'VERIFIED')
        self.assertEqual(case['totals'], dict(accepted='10', amount='30'))
        again = run_case(self.db, 'staging-batch')
        self.assertEqual(again['events'], case['events'])

    def test_staging_flag_contract(self):
        with self.assertRaisesRegex(Rejected, 'staging is only available'):
            submit(self.db, 'seed', dict(scene_id='o', event_id='o', expected_version=0,
                                         mode='odorize', model_version=1, inventory=10, retained=5,
                                         staging=True))
        self.seed('joint-off', staging=False)
        receipt = self.tick('joint-off', 1, 10)
        self.assertEqual(receipt['custody']['status'], 'ELIGIBLE')
        self.assertEqual(show(self.db, 'joint-off')['totals']['amount'], '30')
        with self.assertRaisesRegex(Rejected, 'batch custody requires'):
            submit(self.db, 'batch', dict(scene_id='joint-off', event_id='b', expected_version=2,
                                          tick=2, action='sign', first_tick=1, last_tick=1,
                                          capacity=20))

    def test_low_odor_cell_is_still_eligible_when_meter_matches(self):
        self.seed()
        first = self.tick('s', 1, 10)
        second = self.tick('s', 2, 15)
        self.assertEqual(first['status'], 'STAGED')
        self.assertEqual(second['custody']['staging']['concentration'], '4/3')
        self.assertEqual(second['custody']['staging']['concentration_class'], 'LOW')
        self.assertTrue(second['custody']['staging']['eligible'])
        # No per-tick accepted volume or amount is booked.
        self.assertEqual(show(self.db, 's')['totals'], dict(accepted='0', amount='0'))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM readings').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM adjustments').fetchone()[0], 0)

    def test_ineligible_reasons_are_persisted_per_tick(self):
        self.seed()
        missing = self.tick('s', 1, 10, reading=None)
        untrusted = self.tick('s', 2, 10, reading=meter(5, trusted=False))
        mismatch = self.tick('s', 3, 10, reading=meter('11/2'))
        short = self.tick('s', 4, 10, reading=None, branches=COLD)
        self.assertEqual(missing['reasons'], ['MISSING_READING'])
        self.assertEqual(untrusted['reasons'], ['UNTRUSTED_READING'])
        self.assertEqual(mismatch['reasons'], ['VOLUME_MISMATCH'])
        self.assertIn('SUPPLY_SHORT', short['reasons'])
        for receipt in (missing, untrusted, mismatch, short):
            self.assertEqual(receipt['status'], 'HELD')
        # Physical evidence still exists for every tick.
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM delivery_evidence').fetchone()[0], 4)

    def test_sign_spanning_ineligible_tick_rejects_whole_order(self):
        self.seed()
        self.tick('s', 1, 10)
        self.tick('s', 2, 15, reading=None)
        version_before = show(self.db, 's')['version']
        with self.assertRaisesRegex(Rejected, 'cannot join a batch'):
            submit(self.db, 'batch', dict(scene_id='s', event_id='bad', expected_version=3, tick=3,
                                          action='sign', first_tick=1, last_tick=2, capacity=30))
        view = show(self.db, 's')
        self.assertEqual(view['version'], version_before)
        self.assertEqual(view['batch_ledger']['batches'], [])

    def test_two_cell_capacity_25_signs_one_batch_at_8_over_5(self):
        self.seed()
        self.tick('s', 1, 10)
        self.tick('s', 2, 15)
        out = submit(self.db, 'batch', dict(scene_id='s', event_id='sign', expected_version=3,
                                            tick=3, action='sign', first_tick=1, last_tick=2,
                                            capacity=25))
        batch, = out['batch']['batches']
        self.assertEqual((batch['ticks'], batch['volume'], batch['mass'], batch['concentration']),
                         ([1, 2], '25', '40', '8/5'))
        self.assertEqual(out['batch']['first_batch']['required_vehicle'], '25')

    def test_two_cell_capacity_24_signs_nothing_and_cells_remain_usable(self):
        self.seed()
        self.tick('s', 1, 10)
        self.tick('s', 2, 15)
        with self.assertRaisesRegex(Rejected, 'no feasible batch partition'):
            submit(self.db, 'batch', dict(scene_id='s', event_id='sign24', expected_version=3,
                                          tick=3, action='sign', first_tick=1, last_tick=2,
                                          capacity=24))
        view = show(self.db, 's')
        self.assertEqual(view['batch_ledger']['batches'], [])
        self.assertEqual(len(view['staging']), 2)
        # The same cells can still be processed under the workable capacity.
        out = submit(self.db, 'batch', dict(scene_id='s', event_id='sign25', expected_version=3,
                                            tick=3, action='sign', first_tick=1, last_tick=2,
                                            capacity=25))
        self.assertEqual(out['status'], 'SIGNED')

    def test_policy_tie_break_on_three_cells(self):
        self.three_cells()
        first_min = submit(self.db, 'batch', dict(
            scene_id='s', event_id='a', expected_version=4, tick=4, action='sign',
            first_tick=1, last_tick=3, capacity=27, policy='FIRST_BATCH_MIN'))
        self.assertEqual([(b['ticks'], b['volume']) for b in first_min['batch']['batches']],
                         [([1], '10'), ([2, 3], '27')])
        self.assertEqual(first_min['batch']['first_batch']['required_vehicle'], '10')

        self.three_cells('m')
        max_min = submit(self.db, 'batch', dict(
            scene_id='m', event_id='a', expected_version=4, tick=4, action='sign',
            first_tick=1, last_tick=3, capacity=27, policy='MAX_BATCH_MIN'))
        self.assertEqual([(b['ticks'], b['volume']) for b in max_min['batch']['batches']],
                         [([1, 2], '25'), ([3], '12')])
        self.assertEqual(max_min['batch']['first_batch']['required_vehicle'], '25')
        # Both policies respect the closed concentration band and capacity.
        for out in (first_min, max_min):
            for batch in out['batch']['batches']:
                concentration = F(batch['concentration'])
                self.assertGreaterEqual(concentration, F(3, 2))
                self.assertLessEqual(concentration, F(5, 2))
                self.assertLessEqual(F(batch['volume']), F(27))

    def test_default_policy_is_first_batch_min(self):
        self.three_cells()
        out = submit(self.db, 'batch', dict(scene_id='s', event_id='a', expected_version=4,
                                            tick=4, action='sign', first_tick=1, last_tick=3,
                                            capacity=27))
        self.assertEqual(out['batch']['policy'], 'FIRST_BATCH_MIN')
        self.assertEqual(out['batch']['batches'][0]['ticks'], [1])

    def test_pickup_rules_and_idempotent_replay(self):
        self.three_cells()
        submit(self.db, 'batch', dict(scene_id='s', event_id='sign', expected_version=4, tick=4,
                                      action='sign', first_tick=1, last_tick=3, capacity=27))
        request = dict(scene_id='s', event_id='pick', expected_version=5, tick=5,
                       action='pickup', batch_no=1, vehicle='truck', capacity=10)
        with self.assertRaisesRegex(Rejected, 'capacity is too small'):
            submit(self.db, 'batch', dict(request, event_id='small', capacity=9))
        receipt = submit(self.db, 'batch', request)
        self.assertEqual((receipt['batch']['volume'], receipt['batch']['amount']), ('10', '30'))
        # A different request for the delivered batch is refused.
        with self.assertRaisesRegex(Rejected, 'already been picked up'):
            submit(self.db, 'batch', dict(request, event_id='other', expected_version=6, tick=6,
                                          vehicle='second'))
        # Resending the original request returns the original receipt and books nothing again.
        replay = submit(self.db, 'batch', request)
        self.assertEqual(replay, receipt)
        view = show(self.db, 's')
        self.assertEqual(view['version'], 6)
        self.assertEqual(view['batch_ledger']['accepted'], '10')
        self.assertEqual(view['batch_ledger']['amount'], '30')
        self.assertEqual(view['batch_ledger']['batches'][1]['status'], 'SIGNED')
        # The second batch keeps its members and eligibility.
        self.assertEqual(view['batch_ledger']['batches'][1]['ticks'], [2, 3])

    def test_signed_cells_cannot_move_into_another_batch(self):
        self.three_cells()
        submit(self.db, 'batch', dict(scene_id='s', event_id='sign', expected_version=4, tick=4,
                                      action='sign', first_tick=1, last_tick=3, capacity=27))
        with self.assertRaisesRegex(Rejected, 'already signed into a batch'):
            submit(self.db, 'batch', dict(scene_id='s', event_id='again', expected_version=5,
                                          tick=5, action='sign', first_tick=2, last_tick=2,
                                          capacity=27))

    def test_persistence_and_audit_across_reopen(self):
        self.three_cells()
        sign = submit(self.db, 'batch', dict(scene_id='s', event_id='sign', expected_version=4,
                                             tick=4, action='sign', first_tick=1, last_tick=3,
                                             capacity=27))
        submit(self.db, 'batch', dict(scene_id='s', event_id='pick', expected_version=5, tick=5,
                                      action='pickup', batch_no=1, vehicle='truck', capacity=10))
        self.db.close()
        with closing(connect(self.path)) as reopened:
            view = show(reopened, 's')
            self.assertEqual([b['ticks'] for b in view['batch_ledger']['batches']],
                             [[1], [2, 3]])
            self.assertEqual(view['batch_ledger']['batches'][0]['status'], 'DELIVERED')
            for revision in range(1, view['version'] + 1):
                self.assertEqual(audit(reopened, 's', revision)['status'], 'VERIFIED')
            # Replaying the sign request after reopen returns the stored receipt.
            self.assertEqual(submit(reopened, 'batch', dict(
                scene_id='s', event_id='sign', expected_version=4, tick=4, action='sign',
                first_tick=1, last_tick=3, capacity=27))['batch']['batches'], sign['batch']['batches'])

    def test_unknown_batch_and_range_validation(self):
        self.three_cells()
        with self.assertRaisesRegex(Rejected, 'unknown batch number'):
            submit(self.db, 'batch', dict(scene_id='s', event_id='p', expected_version=4, tick=4,
                                          action='pickup', batch_no=9, vehicle='v', capacity=30))
        with self.assertRaisesRegex(Rejected, 'outside reported'):
            submit(self.db, 'batch', dict(scene_id='s', event_id='r', expected_version=4, tick=4,
                                          action='sign', first_tick=1, last_tick=9, capacity=30))
        with self.assertRaisesRegex(Rejected, 'reversed'):
            submit(self.db, 'batch', dict(scene_id='s', event_id='r2', expected_version=4, tick=4,
                                          action='sign', first_tick=3, last_tick=1, capacity=30))

    def test_partition_helpers_use_exact_arithmetic(self):
        cells = [dict(tick=1, eligible=True, volume=F(10), mass=F(20)),
                 dict(tick=2, eligible=True, volume=F(15), mass=F(20)),
                 dict(tick=3, eligible=True, volume=F(12), mass=F(30))]
        self.assertIsNone(batch_custody.partition(cells[:2], F(24),
                                                  batch_custody.FIRST_BATCH_MIN))
        cuts = batch_custody.partition(cells, F(27), batch_custody.FIRST_BATCH_MIN)
        self.assertEqual(cuts, [1, 3])
        cuts = batch_custody.partition(cells, F(27), batch_custody.MAX_BATCH_MIN)
        self.assertEqual(cuts, [2, 3])
        # Boundary concentrations 3/2 and 5/2 are accepted.
        self.assertTrue(batch_custody._within(F(10), F(15)))
        self.assertTrue(batch_custody._within(F(10), F(25)))
        self.assertFalse(batch_custody._within(F(10), F(149, 10)))


if __name__ == '__main__':
    unittest.main()
