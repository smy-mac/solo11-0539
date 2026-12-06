"""Offline regression for the shared receiving-header (汇管) joint scene.

Covers the exact first-tick brief from the task:

* no witness + empty-pipe settling -> double freeze, zero supply, zero sign-off;
* the steady-dispatch convention re-finds the 800/3 kPa full-supply point;
* witness [260,280] makes both conventions find the full point while
  [225,240] has no compatible point and rolls the whole tick back;
* the witnessed first tick books 20 points; the continuation tick with a
  250 kPa form still compensates to 20/3 Sm3 and concentration 2 but is
  held for HEADER_PRESSURE_MISMATCH while its physical/or odor ledger commits;
* after reopening the book, the matching third tick reaches 40 and the second
  tick stays held; the reading-revision entry checks the corrected tick's
  adopted header pressure;
* a zero-flow locked first tick followed by a 300 K warm-up tick without reset
  keeps both branches locked at zero flow.
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path

from gas_regulator import header, regulate
from gas_regulator.audit import audit
from gas_regulator.demo import FIXTURES, run_case
from gas_regulator.inputs import Rejected, normalize
from gas_regulator.service import show, submit
from gas_regulator.storage import connect, initialize

ROOT = Path(__file__).resolve().parents[1]

DEMAND = '20/3'
GOOD_READING = dict(volume='5/2', pressure='800/3', temperature=300, trusted=True)
BAD_PRESSURE_READING = dict(volume='8/3', pressure=250, temperature=300, trusted=True)
WARM_CONDITIONS = dict(inlet_pressure=300, inlet_temperature=300,
                       ambient_temperature=300, heat=0, reset=False)
FIRST_CONDITIONS = dict(inlet_pressure=300, inlet_temperature=295,
                        ambient_temperature=295, heat=0, reset=False)
_DEFAULT_READING = object()


def branches(conditions=FIRST_CONDITIONS):
    return {name: dict(conditions) for name in ('A', 'B')}


def seed_payload(scene, event='seed', **overrides):
    payload = dict(scene_id=scene, event_id=event, expected_version=0, mode='joint',
                   model_version=1, topology='header', inventory=100, retained='40/3')
    payload.update(overrides)
    return payload


def tick_payload(scene, event, version, tick=1, *, reading=_DEFAULT_READING, witness=None,
                 settle=None, conditions=FIRST_CONDITIONS, demand=DEMAND,
                 pump=None, refill=0):
    payload = dict(scene_id=scene, event_id=event, expected_version=version, tick=tick,
                   demand=demand, branches=branches(conditions),
                   pump=pump or dict(action='hold'), refill=refill)
    payload['reading'] = GOOD_READING if reading is _DEFAULT_READING else reading
    if witness is not None:
        payload['header_witness'] = witness
    if settle is not None:
        payload['header_settle'] = settle
    return payload


class HeaderManifoldRegression(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'header.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)

    def row(self, sql, params=()):
        return tuple(self.db.execute(sql, params).fetchone())

    def count(self, table, scene):
        return self.db.execute(f'SELECT COUNT(*) FROM {table} WHERE scene=?', (scene,)).fetchone()[0]

    def seed(self, scene='header-case'):
        return submit(self.db, 'seed', seed_payload(scene))

    def test_empty_pipe_settle_without_witness_locks_both_and_zero_books(self):
        scene = 'header-empty'
        self.seed(scene)
        receipt = submit(self.db, 'tick', tick_payload(scene, 'first-empty', 1))

        self.assertEqual(receipt['status'], 'HELD')
        self.assertEqual(receipt['reasons'],
                         ['SUPPLY_SHORT', 'NO_FLOW', 'VOLUME_MISMATCH',
                          'HEADER_PRESSURE_MISMATCH'])
        reg = receipt['regulate']
        self.assertEqual(reg['outlet_pressure'], '200')
        self.assertEqual((reg['demand'], reg['quantity'], reg['unmet'], reg['supply']),
                         ('20/3', '0', '20/3', 'SHORT'))
        self.assertIsNone(reg['outlet_temperature'])
        for name in ('A', 'B'):
            entry = reg['branches'][name]
            self.assertEqual((entry['status'], entry['flow'], entry['reasons']),
                             ('FROZEN', '0', ['FROZE']))
            self.assertEqual((entry['pressure_head'], entry['pressure_loss'],
                              entry['ambient_loss'], entry['temperature'], entry['limit']),
                             ('100', '8', '0', '287', '0'))
        block = reg['header']
        self.assertEqual(block['convention'], 'previous')
        self.assertEqual(block['settle_basis'], 'EMPTY_PIPE')
        self.assertEqual(block['start_pressure'], '200')
        self.assertEqual(block['compatible_points'], ['200', '800/3'])
        self.assertEqual((block['adopted_pressure'], block['adopted_quantity']), ('200', '0'))
        self.assertEqual(block['selection'], 'SETTLED_FROM_START')
        self.assertFalse(block['maintained'])
        self.assertFalse(block['switched'])
        self.assertTrue(block['consistency']['exact'])
        self.assertEqual(block['consistency']['residual'], '0')

        odor = receipt['odorize']
        self.assertIsNone(odor['concentration'])
        self.assertEqual(odor['classification'], 'NO_FLOW')
        self.assertEqual((odor['released'], odor['injected'], odor['retained_after']),
                         ('0', '0', '40/3'))
        self.assertEqual(odor['pump_after'],
                         dict(status='READY', generation=1, inventory='100'))

        custody = receipt['custody']
        self.assertEqual(custody['status'], 'HELD')
        self.assertEqual((custody['standard'], custody['error'],
                         custody['accepted'], custody['amount']),
                         ('20/3', '20/3', '0', '0'))
        self.assertEqual((custody['header_pressure'], custody['meter_pressure']),
                         ('200', '800/3'))
        self.assertEqual(custody['totals']['amount'], '0')

        # Only the adopted zero-flow工况 reached the branch ledger.
        self.assertEqual(self.row('SELECT version,next_tick FROM scenes WHERE scene=?', (scene,)),
                         (2, 2))
        for name in ('A', 'B'):
            state, = self.row('SELECT state FROM branches WHERE scene=? AND branch=?',
                              (scene, name))
            self.assertEqual(json.loads(state), dict(status='FROZEN', flow='0'))
        state = json.loads(self.row('SELECT state FROM headers WHERE scene=?', (scene,))[0])
        self.assertEqual((state['adopted_pressure'], state['last_tick']), ('200', 1))
        self.assertEqual(self.count('requests', scene), 2)

    def test_dispatch_convention_without_witness_finds_full_point_and_books_20(self):
        scene = 'header-dispatch'
        self.seed(scene)
        payload = tick_payload(scene, 'first-dispatch', 1, settle='dispatch')
        receipt = submit(self.db, 'tick', payload)

        self.assertEqual(receipt['status'], 'ELIGIBLE')
        reg = receipt['regulate']
        self.assertEqual(reg['outlet_pressure'], '800/3')
        self.assertEqual(reg['quantity'], '20/3')
        self.assertEqual(reg['supply'], 'FULL')
        self.assertEqual((reg['branches']['A']['status'], reg['branches']['A']['flow']),
                         ('READY', '10/3'))
        self.assertEqual((reg['branches']['B']['status'], reg['branches']['B']['flow']),
                         ('READY', '10/3'))
        block = reg['header']
        self.assertEqual(block['convention'], 'dispatch')
        self.assertEqual(block['selection'], 'DISPATCH_MAX_FLOW')
        self.assertEqual(block['compatible_points'], ['200', '800/3'])
        self.assertEqual(block['adopted_pressure'], '800/3')
        self.assertEqual(block['consistency']['residual'], '0')

        self.assertEqual(receipt['odorize']['concentration'], '2')
        self.assertEqual(receipt['odorize']['released'], '40/3')
        self.assertEqual(receipt['odorize']['retained_after'], '40/3')
        self.assertEqual(receipt['odorize']['pump_after']['inventory'], '280/3')

        custody = receipt['custody']
        self.assertEqual((custody['accepted'], custody['amount']), ('20/3', '20'))
        self.assertEqual(custody['totals']['amount'], '20')
        # Same accepted event re-sent returns the original receipt.
        self.assertEqual(submit(self.db, 'tick', payload), receipt)

    def test_both_settle_conventions_agree_under_witness_and_lock(self):
        configs = {name: regulate.CONFIG for name in ('A', 'B')}
        ready = {name: dict(status='READY', flow='0') for name in ('A', 'B')}
        inputs = branches()
        demand = F(DEMAND)

        def solve(conv, witness, starts=ready, prior=None):
            interval = None if witness is None else tuple(F(x) for x in witness)
            adopted, block = header.resolve(
                configs, starts, inputs, demand, interval, conv,
                prior or dict(adopted_pressure='200', last_tick=None))
            return adopted, block

        for conv in ('empty', 'dispatch', 'previous'):
            adopted, block = solve(conv, [260, 280])
            self.assertEqual(str(adopted['pressure']), '800/3', conv)
            self.assertEqual(str(adopted['quantity']), '20/3', conv)
            self.assertEqual(str(adopted['entries']['A']['flow']), '10/3', conv)
            self.assertEqual(str(adopted['entries']['B']['flow']), '10/3', conv)
            self.assertEqual(block['compatible_points'], ['800/3'], conv)

        for conv in ('empty', 'dispatch'):
            with self.assertRaisesRegex(Rejected, 'HEADER_NO_COMPATIBLE_POINT'):
                solve(conv, [225, 240])

        adopted, block = solve('empty', None)
        self.assertEqual(str(adopted['pressure']), '200')
        self.assertEqual(str(adopted['quantity']), '0')
        self.assertEqual(adopted['entries']['A']['status'], 'FROZEN')
        self.assertEqual(adopted['entries']['B']['status'], 'FROZEN')

        adopted, block = solve('dispatch', None)
        self.assertEqual(str(adopted['pressure']), '800/3')
        self.assertEqual(str(adopted['quantity']), '20/3')

        # Continuing from the previous full working point keeps it.
        adopted, block = solve('previous', None,
                               prior=dict(adopted_pressure='800/3', last_tick=1))
        self.assertEqual(str(adopted['pressure']), '800/3')
        self.assertTrue(block['maintained'])

        # Tick-open freeze lock overrides any warming of candidate pressure.
        locked = {name: dict(status='FROZEN', flow='0') for name in ('A', 'B')}
        warm_inputs = branches(WARM_CONDITIONS)
        adopted, block = header.resolve(
            configs, locked, warm_inputs, demand, None, 'previous',
            dict(adopted_pressure='200', last_tick=1))
        self.assertEqual(str(adopted['pressure']), '200')
        self.assertEqual(str(adopted['quantity']), '0')
        self.assertEqual(adopted['entries']['A']['status'], 'FROZEN')
        self.assertEqual(adopted['entries']['A']['reasons'], ['RESET_REQUIRED'])
        self.assertEqual(block['compatible_points'], ['200'])
        self.assertTrue(block['maintained'])

    def test_blocking_witness_rolls_back_and_compatible_application_reuses_tick(self):
        blocked_scene = 'header-block'
        self.seed(blocked_scene)
        blocked = tick_payload(blocked_scene, 'blocked-225-240', 1, witness=[225, 240])
        with self.assertRaisesRegex(Rejected, 'HEADER_NO_COMPATIBLE_POINT'):
            submit(self.db, 'tick', blocked)

        # Whole tick returned: tick number, branch states and pump/tank unchanged.
        self.assertEqual(self.row('SELECT version,next_tick FROM scenes WHERE scene=?',
                                 (blocked_scene,)), (1, 1))
        self.assertEqual(self.count('requests', blocked_scene), 1)
        for table in ('regulation', 'branch_steps', 'odor_steps', 'delivery_evidence',
                      'readings', 'qualifications', 'adjustments'):
            self.assertEqual(self.count(table, blocked_scene), 0, table)
        for name in ('A', 'B'):
            state, = self.row('SELECT state FROM branches WHERE scene=? AND branch=?',
                              (blocked_scene, name))
            self.assertEqual(state, json.dumps(dict(flow='0', status='READY'),
                                               sort_keys=True, separators=(',', ':')))
        pump, = self.row('SELECT data FROM pumps WHERE scene=?', (blocked_scene,))
        self.assertEqual(json.loads(pump),
                         dict(status='READY', generation=1, inventory='100'))
        self.assertEqual(self.row('SELECT mass FROM retention WHERE scene=?',
                                  (blocked_scene,))[0], '40/3')
        header_state = json.loads(self.row('SELECT state FROM headers WHERE scene=?',
                                           (blocked_scene,))[0])
        self.assertEqual((header_state['adopted_pressure'], header_state['last_tick']),
                         ('200', None))

        # A new application with a compatible interval processes the same tick.
        retry = tick_payload(blocked_scene, 'accepted-260-280', 1, witness=[260, 280])
        receipt = submit(self.db, 'tick', retry)
        self.assertEqual(receipt['status'], 'ELIGIBLE')
        self.assertEqual(receipt['regulate']['outlet_pressure'], '800/3')
        self.assertEqual(receipt['custody']['amount'], '20')
        self.assertEqual(self.row('SELECT version,next_tick FROM scenes WHERE scene=?',
                                  (blocked_scene,)), (2, 2))
        self.assertEqual(self.count('requests', blocked_scene), 2)
        self.assertEqual(submit(self.db, 'tick', retry), receipt)
        # The rejected event was never journaled.
        self.assertEqual(self.row('SELECT COUNT(*) FROM requests WHERE scene=? AND event=?',
                                  (blocked_scene, 'blocked-225-240'))[0], 0)

        # The [260,280] band on its own fresh ledger is the witnessed first tick.
        band_scene = 'header-band'
        self.seed(band_scene)
        receipt = submit(self.db, 'tick',
                         tick_payload(band_scene, 'band-first', 1, witness=[260, 280]))
        self.assertEqual(receipt['regulate']['header']['witness'], ['260', '280'])
        self.assertEqual(receipt['regulate']['header']['compatible_points'], ['800/3'])
        self.assertEqual(receipt['custody']['totals']['amount'], '20')

    def test_continuation_mismatch_reopen_third_tick_and_revision_chain(self):
        scene = 'header-chain'
        self.seed(scene)

        first = submit(self.db, 'tick',
                       tick_payload(scene, 'chain-t1', 1, witness=[260, 280]))
        self.assertEqual(first['status'], 'ELIGIBLE')
        self.assertEqual(first['custody']['amount'], '20')
        self.assertEqual(first['odorize']['concentration'], '2')

        # Second tick, same physical工况, no witness (previous point persists);
        # the form compensates to exactly 20/3 but its 250 kPa absolute
        # pressure contradicts the adopted 800/3 header P.
        second = submit(self.db, 'tick',
                        tick_payload(scene, 'chain-t2', 2, 2, reading=BAD_PRESSURE_READING))
        self.assertEqual(second['status'], 'HELD')
        self.assertEqual(second['reasons'], ['HEADER_PRESSURE_MISMATCH'])
        custody2 = second['custody']
        self.assertEqual((custody2['standard'], custody2['error']), ('20/3', '0'))
        self.assertEqual((custody2['accepted'], custody2['amount']), ('0', '0'))
        self.assertEqual((custody2['header_pressure'], custody2['meter_pressure']),
                         ('800/3', '250'))
        self.assertEqual(custody2['totals']['amount'], '20')
        reg2 = second['regulate']
        self.assertEqual(reg2['outlet_pressure'], '800/3')
        self.assertEqual(reg2['quantity'], '20/3')
        self.assertEqual((reg2['branches']['A']['flow'], reg2['branches']['B']['flow']),
                         ('10/3', '10/3'))
        self.assertTrue(reg2['header']['maintained'])
        self.assertEqual(reg2['header']['settle_basis'], 'PREVIOUS_TICK')
        # Supply and odor performance really happened and is journaled.
        self.assertEqual(second['odorize']['concentration'], '2')
        self.assertEqual(second['odorize']['released'], '40/3')
        self.assertEqual(second['odorize']['retained_after'], '40/3')
        self.assertEqual(second['odorize']['pump_after']['inventory'], '260/3')
        qual2, = self.row(
            'SELECT data FROM qualifications WHERE scene=? AND tick=2 AND reading_revision=1',
            (scene,))
        self.assertEqual(json.loads(qual2)['reasons'], ['HEADER_PRESSURE_MISMATCH'])
        raw2, = self.row('SELECT raw FROM readings WHERE scene=? AND tick=2', (scene,))
        self.assertEqual(json.loads(raw2)['pressure'], '250')

        # Reopen the book through a fresh connection, as the duty handoff does.
        with closing(connect(self.path)) as reopened:
            self.assertEqual(show(reopened, scene)['version'], 3)
            self.assertEqual(show(reopened, scene)['header']['adopted_pressure'], '800/3')

            third = submit(reopened, 'tick',
                           tick_payload(scene, 'chain-t3', 3, 3))
            self.assertEqual(third['status'], 'ELIGIBLE')
            self.assertEqual(third['custody']['amount'], '20')
            self.assertEqual(third['custody']['totals']['amount'], '40')

            # Tick 2 is still held at its initial revision.
            held_revisions = reopened.execute(
                'SELECT reading_revision FROM qualifications WHERE scene=? AND tick=2 '
                'ORDER BY reading_revision', (scene,)).fetchall()
            self.assertEqual([r[0] for r in held_revisions], [1])
            self.assertEqual(json.loads(
                reopened.execute('SELECT data FROM qualifications WHERE scene=? AND tick=2',
                                 (scene,)).fetchone()[0])['status'], 'HELD')

            # Correction entry uses the corrected tick's stored header P.
            revise_good = dict(scene_id=scene, event_id='chain-rev-good', expected_version=4,
                               tick=2, action='revise', reading_revision=1,
                               reason='restore manifold meter pressure',
                               reading=GOOD_READING)
            revised = submit(reopened, 'custody', revise_good)
            self.assertEqual(revised['custody']['status'], 'ELIGIBLE')
            self.assertEqual(revised['custody']['reasons'], [])
            self.assertEqual(revised['custody']['delta'],
                             dict(accepted='20/3', amount='20'))
            self.assertEqual(revised['custody']['totals']['amount'], '60')

            report = audit(reopened, scene, 5)
            self.assertEqual(report['status'], 'VERIFIED', report.get('first_difference'))
            self.assertEqual(report['totals']['journal']['amount'], '60')

            # A further correction that still carries the wrong table pressure
            # is held again against the same adopted P.
            revise_bad = dict(scene_id=scene, event_id='chain-rev-bad', expected_version=5,
                              tick=2, action='revise', reading_revision=2,
                              reason='wrong pressure again', reading=BAD_PRESSURE_READING)
            rerevised = submit(reopened, 'custody', revise_bad)
            self.assertEqual(rerevised['custody']['status'], 'HELD')
            self.assertEqual(rerevised['custody']['reasons'], ['HEADER_PRESSURE_MISMATCH'])
            self.assertEqual(rerevised['custody']['delta']['amount'], '-20')
            self.assertEqual(rerevised['custody']['totals']['amount'], '40')

            final_report = audit(reopened, scene, 6)
            self.assertEqual(final_report['status'], 'VERIFIED',
                             final_report.get('first_difference'))
            self.assertEqual(final_report['totals']['amount'], '40')
            self.assertEqual(show(reopened, scene)['totals']['amount'], '40')
            self.assertEqual(len(show(reopened, scene)['events']), 6)

    def test_warmed_locked_branches_keep_zero_flow_without_reset(self):
        scene = 'header-warm-lock'
        self.seed(scene)
        first = submit(self.db, 'tick', tick_payload(scene, 'warm-t1', 1,
                                                     reading=GOOD_READING))
        self.assertEqual(first['regulate']['outlet_pressure'], '200')
        self.assertEqual(first['regulate']['branches']['A']['status'], 'FROZEN')

        # Both branch gas and ambient rise to 300 K; no reset is given.
        second = submit(self.db, 'tick',
                        tick_payload(scene, 'warm-t2', 2, 2, reading=None,
                                     conditions=WARM_CONDITIONS))
        reg = second['regulate']
        self.assertEqual(reg['outlet_pressure'], '200')
        self.assertEqual(reg['quantity'], '0')
        self.assertEqual(reg['supply'], 'SHORT')
        for name in ('A', 'B'):
            entry = reg['branches'][name]
            self.assertEqual((entry['status'], entry['flow'], entry['reasons']),
                             ('FROZEN', '0', ['RESET_REQUIRED']))
        block = reg['header']
        self.assertEqual(block['compatible_points'], ['200'])
        self.assertEqual(block['settle_basis'], 'PREVIOUS_TICK')
        self.assertTrue(block['maintained'])
        self.assertFalse(block['switched'])

        self.assertIsNone(second['odorize']['concentration'])
        self.assertEqual(second['odorize']['retained_after'], '40/3')
        self.assertEqual(second['custody']['reasons'],
                         ['SUPPLY_SHORT', 'NO_FLOW', 'MISSING_READING'])
        self.assertEqual(second['custody']['totals']['amount'], '0')

        for name in ('A', 'B'):
            state, = self.row('SELECT state FROM branches WHERE scene=? AND branch=?',
                              (scene, name))
            self.assertEqual(json.loads(state), dict(status='FROZEN', flow='0'))
        self.assertEqual(self.row('SELECT version,next_tick FROM scenes WHERE scene=?',
                                  (scene,)), (3, 3))

    def test_header_fixture_case_runs_through_demo_and_audit(self):
        case = run_case(self.db, 'header-manifold')
        self.assertEqual(case['status'], 'VERIFIED')
        self.assertEqual(case['assertions'], 5)
        self.assertEqual(case['totals']['amount'], '60')
        # Rerun is idempotent and re-audits.
        self.assertEqual(run_case(self.db, 'header-manifold')['totals']['amount'], '60')
        self.assertEqual(self.row('SELECT COUNT(*) FROM headers'), (1,))
        view = show(self.db, 'header-manifold')
        self.assertEqual(view['header']['adopted_pressure'], '800/3')
        self.assertEqual(view['version'], 5)

    def test_cli_demo_show_and_audit_for_header_scene(self):
        executable = sys.executable or shutil.which('python3') or str(
            Path(sys.base_prefix) / 'bin' / 'python3')

        def cli(*args, db_path=None, code=0):
            run = subprocess.run([executable, '-B', '-m', 'gas_regulator', '--db',
                                  str(db_path or self.path), *args],
                                 cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(run.returncode, code, run.stderr + run.stdout)
            return json.loads(run.stdout)

        result = cli('demo', '--case', 'header-manifold')
        self.assertEqual(result['status'], 'VERIFIED')
        header_case = result['cases'][0]
        self.assertEqual(header_case['status'], 'VERIFIED')
        self.assertEqual(header_case['totals']['amount'], '60')

        view = cli('show', '--scene', 'header-manifold')
        self.assertEqual(view['version'], 5)
        self.assertEqual(view['header']['adopted_pressure'], '800/3')
        receipt_t2 = next(event for event in view['events']
                          if event.get('tick') == 2 and event['event_id'] == 'hm-04-second')
        self.assertEqual(receipt_t2['custody']['reasons'], ['HEADER_PRESSURE_MISMATCH'])

        report = cli('audit', '--scene', 'header-manifold', '--revision', '5')
        self.assertEqual(report['status'], 'VERIFIED')
        self.assertEqual(report['totals']['journal']['amount'], '60')

        # `demo --case all` includes the new joint header scene on a fresh book.
        all_db = self.path.parent / 'all.sqlite'
        all_db.parent.mkdir(parents=True, exist_ok=True)
        init_run = subprocess.run([executable, '-B', '-m', 'gas_regulator', '--db',
                                    str(all_db), 'init'], cwd=ROOT,
                                   capture_output=True, text=True)
        self.assertEqual(init_run.returncode, 0, init_run.stderr)
        all_result = cli('demo', '--case', 'all', db_path=all_db)
        self.assertEqual(all_result['status'], 'VERIFIED')
        self.assertIn('header-manifold', [case['case'] for case in all_result['cases']])

    def test_normalization_aliases_and_strict_unknown_fields(self):
        raw = tick_payload('alias-scene', 'alias-t1', 1,
                           witness=['260', '280'], settle='full')
        raw['witness'] = raw.pop('header_witness')
        raw['settle'] = raw.pop('header_settle')
        normalized = normalize('tick', raw)
        self.assertEqual(normalized['header_witness'], ['260', '280'])
        self.assertEqual(normalized['header_settle'], 'dispatch')

        seed_raw = seed_payload('alias-seed')
        seed_raw.pop('topology')
        seed_raw['manifold'] = True
        self.assertEqual(normalize('seed', seed_raw)['topology'], 'header')

        bad = tick_payload('x', 'x', 1)
        bad['mystery_field'] = 1
        with self.assertRaisesRegex(Rejected, 'unexpected fields'):
            normalize('tick', bad)
        with self.assertRaisesRegex(Rejected, 'low <= high'):
            normalize('tick', tick_payload('x', 'x', 1, witness=[280, 260]))

    def test_checked_in_blocked_fixture_is_rejected_with_rollback(self):
        from gas_regulator.inputs import load
        seed_file = load(FIXTURES / 'header-manifold' / '01-seed.json')
        blocked_file = load(FIXTURES / 'header-manifold' / '02-blocked.json')
        submit(self.db, 'seed', seed_file)
        with self.assertRaisesRegex(Rejected, 'HEADER_NO_COMPATIBLE_POINT'):
            submit(self.db, 'tick', blocked_file)
        self.assertEqual(self.row('SELECT version,next_tick FROM scenes WHERE scene=?',
                                  ('header-manifold',)), (1, 1))
        self.assertEqual(self.count('requests', 'header-manifold'), 1)
        self.assertEqual(self.count('regulation', 'header-manifold'), 0)

    def test_legacy_joint_scene_has_no_header_account_and_keeps_fixed_pressure(self):
        from gas_regulator.demo import run_case as _run
        case = _run(self.db, 'demand-step')
        self.assertEqual(case['totals']['amount'], '90')
        self.assertEqual(self.row('SELECT COUNT(*) FROM headers'), (0,))
        view = show(self.db, 'demand-step')
        self.assertIsNone(view['header'])
        t1 = next(event for event in view['events'] if event.get('tick') == 1)
        self.assertNotIn('header', t1['regulate'])
        self.assertEqual(t1['regulate']['branches']['A']['flow'], '10')


if __name__ == '__main__':
    unittest.main()
