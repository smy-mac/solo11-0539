import copy
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import gas_regulator
from gas_regulator.audit import audit
from gas_regulator.demo import FIXTURES, run_case
from gas_regulator.inputs import Rejected, load
from gas_regulator.service import show, submit
from gas_regulator.storage import connect, initialize


ROOT = Path(__file__).resolve().parents[1]


def fixture(case, filename):
    return load(FIXTURES / case / f'{filename}.json')


class Baseline(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'test.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)

    def row(self, sql, params=()):
        return tuple(self.db.execute(sql, params).fetchone())

    def first_joint(self):
        submit(self.db, 'seed', fixture('meter-recovery', '01-seed'))
        return submit(self.db, 'tick', fixture('meter-recovery', '02-tick'))

    def test_local_import_and_cli_modes(self):
        print(gas_regulator.__file__)
        self.assertEqual(Path(gas_regulator.__file__).resolve(), ROOT / 'gas_regulator/__init__.py')

        executable = sys.executable or shutil.which('python3') or str(Path(sys.base_prefix) / 'bin' / 'python3')

        def cli(*args, code=0):
            run = subprocess.run([executable, '-B', '-m', 'gas_regulator', '--db',
                                  str(self.path), *args], cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(run.returncode, code, run.stderr + run.stdout)
            return json.loads(run.stdout)

        self.assertEqual(cli('init')['schema_version'], 1)
        for case, command, status in [('regulate-alone', 'regulate', 'FULL'),
                                      ('odor-normal', 'odorize', 'IN_RANGE'),
                                      ('custody-alone', 'custody', 'ELIGIBLE')]:
            cli('seed', '--file', str(FIXTURES / case / '01-seed.json'))
            number = '04' if command == 'custody' else '02'
            self.assertEqual(cli(command, 'apply', '--file',
                                 str(FIXTURES / case / f'{number}-{command}.json'))['status'], status)
            self.assertEqual(cli('show', '--scene', case)['version'], 2)
            self.assertEqual(cli('audit', '--scene', case, '--revision', '2')['status'], 'VERIFIED')
        cli('custody', 'apply', '--file', str(FIXTURES / 'custody-alone/02-custody.json'), code=2)
        self.db.execute("UPDATE adjustments SET data='{}' WHERE scene='custody-alone'")
        self.assertIn('adjustments', cli('audit', '--scene', 'custody-alone', '--revision', '2',
                                        code=5)['first_difference']['field'])

    def test_joint_demand_step_delay(self):
        case = run_case(self.db, 'demand-step')
        self.assertEqual(case['totals']['amount'], '90')
        data, = self.row('SELECT data FROM qualifications WHERE scene=? AND tick=2', ('demand-step',))
        self.assertEqual(json.loads(data)['reasons'], ['ODOR_LOW'])
        self.assertEqual(self.row('SELECT mass FROM retention'), ('40',))
        self.assertEqual(run_case(self.db, 'demand-step'), case)
        self.assertEqual(self.row('SELECT COUNT(*) FROM requests'), (4,))

    def test_joint_freeze_reset_and_zero_flow_hold(self):
        case = run_case(self.db, 'freeze-reset')
        self.assertEqual(case['totals']['amount'], '60')
        self.assertEqual([r['status'] for r in case['events'][1:]], ['ELIGIBLE', 'HELD', 'HELD', 'ELIGIBLE'])
        raw, = self.row('SELECT raw FROM readings WHERE tick=2')
        self.assertIsNone(json.loads(raw))
        data, = self.row('SELECT data FROM odor_steps WHERE tick=3')
        self.assertEqual((json.loads(data)['released'], json.loads(data)['retained_after']), ('0', '20'))

    def test_independent_thermal_boundaries_and_head(self):
        run_case(self.db, 'regulate-alone')
        self.assertEqual(self.row('SELECT COUNT(*) FROM branch_steps'), (10,))
        data, = self.row("SELECT data FROM branch_steps WHERE tick=5 AND branch='A'")
        self.assertEqual((json.loads(data)['pressure_loss'], json.loads(data)['flow']), ('4', '5'))

    def test_independent_pump_limits_fault_repair(self):
        run_case(self.db, 'odor-normal')
        run_case(self.db, 'odor-failure')
        data, = self.row("SELECT data FROM pumps WHERE scene='odor-failure'")
        self.assertEqual(json.loads(data), {'generation': 3, 'inventory': '0', 'status': 'READY'})
        data, = self.row("SELECT data FROM odor_steps WHERE scene='odor-failure' AND tick=2")
        self.assertEqual((json.loads(data)['released'], json.loads(data)['injected']), ('20', '0'))

    def test_independent_meter_compensation_and_rejection(self):
        result = run_case(self.db, 'custody-alone')
        self.assertEqual(result['totals']['amount'], '30')
        self.assertEqual(self.row('SELECT COUNT(*) FROM requests'), (3,))
        stored, = self.row('SELECT data FROM delivery_evidence WHERE tick=2 AND joint_tick IS NULL')
        self.assertEqual(json.loads(stored)['source'], 'synthetic delivery')

    def test_meter_revisions_and_both_atomic_recoveries(self):
        self.first_joint()
        submit(self.db, 'custody', fixture('meter-recovery', '03-custody'))
        for command, filename, stage, counts, total in (
            ('custody', '04-custody', 'after_revision', (1, 2, 3), '0'),
            ('tick', '05-tick', 'after_odor', (1, 3, 4), '297/10'),
        ):
            request = fixture('meter-recovery', filename)

            def interrupt(label):
                if label == stage:
                    raise sqlite3.OperationalError('interrupted write')

            with self.assertRaisesRegex(sqlite3.OperationalError, 'interrupted'):
                submit(self.db, command, request, interrupt)
            with closing(connect(self.path)) as reopened:
                tables = ('odor_steps', 'readings', 'requests')
                for table, count in zip(tables, counts):
                    self.assertEqual(reopened.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], count)
                self.assertEqual(show(reopened, 'meter-recovery')['totals']['amount'], total)
                self.assertEqual(reopened.execute('SELECT mass FROM retention').fetchone()[0], '20')
                self.assertEqual(json.loads(reopened.execute('SELECT data FROM pumps').fetchone()[0])['inventory'], '90')
                receipt = submit(reopened, command, request)
                self.assertEqual(submit(reopened, command, request), receipt)
        for revision, amount in [(2, '30'), (3, '0'), (4, '297/10'), (5, '597/10')]:
            report = audit(self.db, 'meter-recovery', revision)
            self.assertEqual(report['status'], 'VERIFIED')
            self.assertEqual(report['totals']['journal']['amount'], amount)
            self.assertEqual(report['totals']['amount'], amount)
        self.db.execute("UPDATE adjustments SET data=? WHERE tick=1 AND reading_revision=3",
                        ('{"amount":"29","accepted":"99/10"}',))
        self.assertEqual(audit(self.db, 'meter-recovery', 3)['status'], 'VERIFIED')
        self.assertEqual(audit(self.db, 'meter-recovery', 4)['first_difference']['field'],
                         'adjustments[2].data.amount')

    def test_normalization_keys_and_stale_versions(self):
        receipt = self.first_joint()
        retry = fixture('meter-recovery', '02-tick')
        retry['demand'] = '20/2'
        retry['reading']['volume'] = '5.000'
        self.assertEqual(submit(self.db, 'tick', retry), receipt)
        retry['demand'] = 8
        with self.assertRaisesRegex(Rejected, 'event key'):
            submit(self.db, 'tick', retry)
        retry['event_id'] = 'new-key'
        with self.assertRaisesRegex(Rejected, 'scene version'):
            submit(self.db, 'tick', retry)
        revise = fixture('meter-recovery', '03-custody')
        submit(self.db, 'custody', revise)
        with self.assertRaisesRegex(Rejected, 'reading revision'):
            submit(self.db, 'custody', dict(revise, event_id='new-revision', expected_version=3))
        self.assertEqual(self.row('SELECT version,next_tick FROM scenes'), (3, 2))

    def test_concurrent_same_base_version_only_one_draw(self):
        submit(self.db, 'seed', fixture('meter-recovery', '01-seed'))
        meeting = threading.Barrier(2, timeout=5)

        def contender(event_id):
            with closing(connect(self.path)) as db:
                version = show(db, 'meter-recovery')['version']
                meeting.wait()
                payload = dict(fixture('meter-recovery', '02-tick'), event_id=event_id, expected_version=version)
                try:
                    return submit(db, 'tick', payload)['status']
                except Rejected as exc:
                    return str(exc)

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertCountEqual(executor.map(contender, ('first', 'second')), ['ELIGIBLE', 'scene version conflict'])
        self.assertEqual(self.row('SELECT COUNT(*) FROM odor_steps'), (1,))
        self.assertEqual(json.loads(self.row('SELECT data FROM pumps')[0])['inventory'], '90')

    def test_zero_demand_overfill_and_pump_preconditions(self):
        submit(self.db, 'seed', fixture('meter-recovery', '01-seed'))
        payload = fixture('meter-recovery', '02-tick')
        for overrides, reason in ((dict(refill=1, pump={'action': 'fault', 'generation': 1}), 'capacity'),
                                  (dict(pump={'action': 'fault', 'generation': 2}), 'generation'),
                                  (dict(pump={'action': 'repair', 'generation': 1}), 'pump state')):
            with self.assertRaisesRegex(Rejected, reason):
                submit(self.db, 'tick', dict(payload, **overrides))
        self.assertEqual(self.row('SELECT COUNT(*) FROM regulation'), (0,))
        self.assertEqual(json.loads(self.row('SELECT data FROM pumps')[0])['generation'], 1)
        for b in payload['branches'].values():
            b['inlet_temperature'] = 250
        receipt = submit(self.db, 'tick', dict(payload, demand=0))
        self.assertEqual(receipt['status'], 'NO_DELIVERY')
        self.assertIsNone(receipt['regulate']['outlet_temperature'])
        self.assertEqual(receipt['regulate']['branches']['A']['status'], 'READY')
        self.assertEqual(receipt['odorize']['retained_after'], '20')
        self.assertIn('NO_DEMAND_POSITIVE_READING', receipt['reasons'])

    def test_concentration_boundaries_and_multiple_reasons(self):
        submit(self.db, 'seed', fixture('custody-alone', '01-seed'))
        template = fixture('custody-alone', '04-custody')
        for tick, value, status in [(1, '3/2', 'ELIGIBLE'), (2, '5/2', 'ELIGIBLE'),
                                    (3, '251/100', 'HELD'), (4, '149/100', 'HELD')]:
            payload = dict(template, tick=tick, expected_version=tick, event_id=f'c{tick}', concentration=value)
            if tick == 4:
                payload.update(supply='SHORT', reading=None)
            result = submit(self.db, 'custody', payload)
            self.assertEqual(result['status'], status)
        self.assertEqual(result['reasons'], ['SUPPLY_SHORT', 'ODOR_LOW', 'MISSING_READING'])

    def test_input_shape_and_numeric_bounds(self):
        submit(self.db, 'seed', fixture('meter-recovery', '01-seed'))
        template = fixture('meter-recovery', '02-tick')
        for invalid in (True, 1.0, '1/0', '1/1000001', '1000001/1000000', 21):
            with self.subTest(invalid=invalid), self.assertRaises(Rejected):
                submit(self.db, 'tick', dict(template, demand=invalid))
        for patch in (dict(tick=1001), dict(tick='1'), dict(unknown=0), dict(tick=2)):
            with self.assertRaises(Rejected):
                submit(self.db, 'tick', dict(template, **patch))
        missing = copy.deepcopy(template)
        del missing['reading']
        with self.assertRaises(Rejected):
            submit(self.db, 'tick', missing)
        self.assertEqual(self.row('SELECT COUNT(*) FROM requests'), (1,))
        with self.assertRaisesRegex(Rejected, 'unknown model version'):
            submit(self.db, 'seed', dict(fixture('meter-recovery', '01-seed'), model_version=2))

    def test_unallocated_branch_freezes_and_frozen_reset_requires_head(self):
        submit(self.db, 'seed', fixture('regulate-alone', '01-seed'))
        first = fixture('regulate-alone', '02-regulate')
        first['branches']['B'].update(inlet_pressure=300, inlet_temperature=290)
        outcome = submit(self.db, 'regulate', first)['regulate']
        self.assertEqual((outcome['branches']['B']['flow'], outcome['branches']['B']['status']), ('0', 'FROZEN'))
        second = fixture('regulate-alone', '03-regulate')
        second['branches']['B'].update(reset=True)
        outcome = submit(self.db, 'regulate', second)['regulate']
        self.assertIn('NO_PRESSURE_HEAD', outcome['branches']['B']['reasons'])
