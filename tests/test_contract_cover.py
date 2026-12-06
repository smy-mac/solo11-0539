import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from gas_regulator.audit import audit
from gas_regulator.demo import FIXTURES, run_case
from gas_regulator.inputs import Rejected, load
from gas_regulator.service import show, submit
from gas_regulator.storage import connect, initialize


def fixture(case, filename):
    return load(FIXTURES / case / f'{filename}.json')


def contract(scene, event, version, action, **fields):
    return dict(scene_id=scene, event_id=event, expected_version=version,
                action=action, **fields)


def terms(contract_id, first_tick, last_tick, volume):
    return dict(contract_id=contract_id, first_tick=first_tick,
                last_tick=last_tick, volume=volume)


class ContractCover(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'test.sqlite'
        self.db = self.enterContext(closing(connect(self.path)))
        initialize(self.db)

    def report_tick(self, scene, tick, version, seed='demand-step', demand=10):
        payload = dict(fixture(seed, '02-tick'), scene_id=scene,
                       event_id=f'tick-{tick}', tick=tick, demand=demand,
                       expected_version=version)
        return submit(self.db, 'tick', payload)

    def register(self, scene, version, *contracts):
        return submit(self.db, 'contract',
                      contract(scene, f'register-{version}', version, 'register',
                               contracts=list(contracts)))

    def issue(self, scene, version, ids, event=None):
        return submit(self.db, 'contract',
                      contract(scene, event or f'issue-{version}', version, 'issue',
                               contract_ids=list(ids)))

    # ------------------------------------------------------------------ narrative

    def test_two_signed_ticks_issue_collect_revision_and_restore(self):
        case = run_case(self.db, 'contract-cover')
        self.assertEqual(case['status'], 'VERIFIED')
        self.assertEqual(case['assertions'], 9)
        scene = 'contract-cover'

        vouchers = {entry['voucher_id']: entry for entry in show(self.db, scene)['cover']['vouchers']}
        # The tie-break protects the window closing first: 甲 (tick 1) and 丙 (tick 2).
        self.assertEqual(vouchers['甲']['support'], [dict(tick=1, amount='10')])
        self.assertEqual(vouchers['丙']['support'], [dict(tick=2, amount='10')])
        self.assertTrue(vouchers['甲']['collected'])
        self.assertEqual(show(self.db, scene)['cover']['totals']['pending'], 1)
        self.assertEqual(show(self.db, scene)['cover']['contracts'],
                         [dict(contract_id='甲', first_tick=1, last_tick=1, volume='10',
                               state='ISSUED', voucher_id='甲'),
                          dict(contract_id='乙', first_tick=1, last_tick=3, volume='10',
                               state='PENDING', voucher_id=None),
                          dict(contract_id='丙', first_tick=2, last_tick=2, volume='10',
                               state='ISSUED', voucher_id='丙')])
        # A repeated collection request answers with the original receipt and gives
        # the voucher away only once.
        collected = submit(self.db, 'contract', fixture('contract-cover', '06-collect'))
        self.assertEqual(collected['status'], 'COLLECTED')
        with self.assertRaisesRegex(Rejected, 'already collected'):
            submit(self.db, 'contract', contract(scene, 'collect-again',
                                                 show(self.db, scene)['version'], 'collect',
                                                 voucher_id='甲'))

    def test_after_loss_voucher_stays_short_and_blocks_new_issue(self):
        scene = 'loss'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('甲', 1, 1, 10), terms('乙', 1, 3, 10))
        first = self.report_tick(scene, 1, 2)
        issued = self.issue(scene, first['version'], ['甲'])
        self.assertEqual(issued['status'], 'ISSUED')
        revision = dict(fixture('meter-recovery', '03-custody'), scene_id=scene,
                        event_id='untrust', expected_version=issued['version'])
        revision['reading']['volume'] = 5
        loss = submit(self.db, 'custody', revision)
        self.assertEqual(loss['cover']['short'], ['甲'])
        self.assertEqual(loss['cover']['shortfall'], '10')
        with self.assertRaisesRegex(Rejected, 'no new issuance'):
            self.issue(scene, loss['version'], ['乙'])
        # The next physical tick is re-evaluated without a new issuance request.
        third = self.report_tick(scene, 2, loss['version'])
        self.assertEqual(third['cover']['short'], ['甲'])
        voucher = show(self.db, scene)['cover']['vouchers'][0]
        self.assertEqual(voucher['voucher_id'], '甲')
        self.assertEqual(voucher['status'], 'SHORT')
        self.assertEqual(voucher['shortfall'], '10')
        self.assertEqual(audit(self.db, scene, third['version'])['status'], 'VERIFIED')

    # ------------------------------------------------------------------ issuance policy

    def test_acceptance_example_issues_both_regardless_of_order(self):
        scene = 'acceptance'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        # 宽窗合同先送到，窄窗合同后送到，两张都必须签出。
        self.register(scene, 1, terms('B', 1, 2, 10), terms('A', 1, 1, 10))
        self.report_tick(scene, 1, 2)
        second = self.report_tick(scene, 2, 3)
        result = self.issue(scene, second['version'], ['B', 'A'])
        self.assertEqual(result['status'], 'ISSUED')
        self.assertEqual([entry['voucher_id'] for entry in result['issued']], ['A', 'B'])
        self.assertEqual(result['unissued'], [])
        self.assertEqual(audit(self.db, scene, result['version'])['status'], 'VERIFIED')

    def test_three_contracts_tie_breaks_to_earliest_closing_window(self):
        scene = 'tiebreak'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('甲', 1, 1, 10), terms('乙', 1, 3, 10), terms('丙', 2, 2, 10))
        self.report_tick(scene, 1, 2)
        second = self.report_tick(scene, 2, 3)
        first = self.issue(scene, second['version'], ['乙', '甲', '丙'])
        self.assertEqual(first['status'], 'PARTIAL')
        self.assertEqual([entry['voucher_id'] for entry in first['issued']], ['甲', '丙'])
        self.assertEqual(first['unissued'],
                         [dict(contract_id='乙', reason='POLICY_TIEBREAK')])
        self.assertEqual(first['basis'], 'EARLIEST_DEADLINE_FIRST_MAX_COUNT')
        self.assertEqual(first['policy'].startswith('maximum number'), True)
        # 甲 loses tick 1, tick 3 arrives with 10 Sm3.  Under the early-window policy
        # 甲 stays short: the new gas does not retroactively bail it out.
        revision = dict(fixture('meter-recovery', '03-custody'), scene_id=scene,
                        event_id='lose', expected_version=first['version'])
        revision['reading']['volume'] = 5
        loss = submit(self.db, 'custody', revision)
        self.assertEqual(loss['cover']['short'], ['甲'])
        third = self.report_tick(scene, 3, loss['version'])
        cover = show(self.db, scene)['cover']
        short = next(entry for entry in cover['vouchers'] if entry['voucher_id'] == '甲')
        self.assertEqual(short['support'], [])
        self.assertEqual(short['status'], 'SHORT')
        self.assertEqual(cover['ticks'][-1], dict(tick=3, accepted='10', allocated='0', free='10'))
        self.assertEqual(audit(self.db, scene, third['version'])['status'], 'VERIFIED')

    def test_late_registering_wide_contract_with_both_mandatory_is_feasible(self):
        scene = 'both'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('A', 1, 1, 10), terms('B', 1, 2, 10))
        self.report_tick(scene, 1, 2)
        second = self.report_tick(scene, 2, 3)
        result = self.issue(scene, second['version'], ['A', 'B'])
        self.assertEqual(result['status'], 'ISSUED')
        self.assertEqual(len(result['issued']), 2)

    # ------------------------------------------------------------------ windows and precision

    def test_exact_split_and_non_adjacent_ticks_support_one_contract(self):
        scene = 'exact'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('半', 1, 1, '3/2'), terms('余', 1, 1, '17/2'))
        first = self.report_tick(scene, 1, 2)
        result = self.issue(scene, first['version'], ['余', '半'])
        self.assertEqual(result['status'], 'ISSUED')
        support = {entry['voucher_id']: entry['support'] for entry in result['issued']}
        self.assertEqual(support['半'], [dict(tick=1, amount='3/2')])
        self.assertEqual(support['余'], [dict(tick=1, amount='17/2')])
        self.assertEqual(audit(self.db, scene, result['version'])['status'], 'VERIFIED')

    def test_window_bounds_future_and_closed_windows(self):
        scene = 'bounds'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('future', 2, 2, 10), terms('closed', 1, 1, 10))
        first = self.report_tick(scene, 1, 2)
        self.assertEqual(first['version'], 3)
        rejected = self.issue(scene, first['version'], ['future'])
        self.assertEqual(rejected['status'], 'UNISSUED')
        self.assertEqual(rejected['unissued'],
                         [dict(contract_id='future', reason='INSUFFICIENT_SUPPORT')])
        # 当前下一拍是 2，末拍仍可在它之后，且首拍算在窗口内。
        self.register(scene, rejected['version'], terms('open', 1, 2, 10))
        self.assertEqual(self.issue(scene, show(self.db, scene)['version'], ['closed'])['status'],
                         'ISSUED')
        self.assertEqual(self.issue(scene, show(self.db, scene)['version'], ['open'])['status'],
                         'UNISSUED')
        self.assertEqual(audit(self.db, scene, show(self.db, scene)['version'])['status'],
                         'VERIFIED')

    def test_no_signature_means_no_cover_even_with_regulated_gas(self):
        scene = 'nosign'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('甲', 1, 1, 10))
        # 冷支路形成短供：调压有量，签收标准体积仍是零，不能作底账。
        payload = dict(fixture('demand-step', '02-tick'), scene_id=scene,
                       event_id='cold', demand=20, expected_version=2)
        payload['branches']['B'].update(inlet_temperature=250)
        cold = submit(self.db, 'tick', payload)
        self.assertEqual(cold['regulate']['supply'], 'SHORT')
        self.assertEqual(cold['regulate']['quantity'], '10')
        self.assertEqual(cold['custody']['accepted'], '0')
        self.assertEqual(show(self.db, scene)['cover']['ticks'],
                         [dict(tick=1, accepted='0', allocated='0', free='0')])
        refused = self.issue(scene, cold['version'], ['甲'])
        self.assertEqual(refused['status'], 'UNISSUED')
        self.assertEqual(refused['unissued'],
                         [dict(contract_id='甲', reason='INSUFFICIENT_SUPPORT')])
        self.assertEqual(audit(self.db, scene, refused['version'])['status'], 'VERIFIED')

    def test_pump_fault_later_tick_cannot_cover(self):
        scene = 'fault'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('后', 3, 3, 10), terms('乙', 1, 3, 10))
        first = self.report_tick(scene, 1, 2)
        # 第 2 拍泵故障：旧格放完，无新剂量；第 3 拍正常工况也只剩零浓度，
        # 失去资格，进不了履约底账。
        failed = dict(fixture('demand-step', '02-tick'), scene_id=scene,
                      event_id='pump-fault', tick=2, demand=10,
                      expected_version=first['version'],
                      pump=dict(action='fault', generation=1))
        denied = submit(self.db, 'tick', failed)
        self.assertEqual(denied['odorize']['reasons'], ['PUMP_FAULT'])
        self.assertEqual(denied['odorize']['concentration'], '2')
        third = self.report_tick(scene, 3, denied['version'])
        self.assertEqual(third['odorize']['concentration'], '0')
        self.assertIn('ODOR_LOW', third['custody']['reasons'])
        self.assertEqual(third['custody']['accepted'], '0')
        cover = show(self.db, scene)['cover']
        self.assertEqual(cover['ticks'][-1], dict(tick=3, accepted='0', allocated='0', free='0'))
        result = self.issue(scene, third['version'], ['后'])
        self.assertEqual(result['status'], 'UNISSUED')
        self.assertEqual(result['unissued'],
                         [dict(contract_id='后', reason='INSUFFICIENT_SUPPORT')])
        self.assertEqual(audit(self.db, scene, result['version'])['status'], 'VERIFIED')

    # ------------------------------------------------------------------ top-up and query

    def test_new_tick_tops_up_short_collected_voucher_before_new_issues(self):
        scene = 'topup'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('乙', 1, 3, 10))
        first = self.report_tick(scene, 1, 2)
        issued = self.issue(scene, first['version'], ['乙'])
        self.assertEqual(issued['issued'][0]['support'], [dict(tick=1, amount='10')])
        revision = dict(fixture('meter-recovery', '03-custody'), scene_id=scene,
                        event_id='untrust', expected_version=issued['version'])
        revision['reading']['volume'] = 5
        loss = submit(self.db, 'custody', revision)
        self.assertEqual(loss['cover']['short'], ['乙'])
        second = self.report_tick(scene, 2, loss['version'])
        voucher = show(self.db, scene)['cover']['vouchers'][0]
        self.assertEqual(voucher['support'], [dict(tick=2, amount='10')])
        self.assertEqual(voucher['status'], 'FULL')
        # 有价凭证恢复足额后才允许签下一张合同。
        self.register(scene, second['version'], terms('新', 1, 2, 10))
        fresh = self.issue(scene, show(self.db, scene)['version'], ['新'])
        self.assertEqual(fresh['status'], 'UNISSUED')
        self.assertEqual(fresh['unissued'],
                         [dict(contract_id='新', reason='INSUFFICIENT_SUPPORT')])
        self.assertEqual(audit(self.db, scene, fresh['version'])['status'], 'VERIFIED')

    def test_issue_group_with_uncoverable_contract_issues_nothing(self):
        scene = 'strict'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('甲', 1, 1, 10), terms('大', 1, 1, 30))
        first = self.report_tick(scene, 1, 2)
        result = self.issue(scene, first['version'], ['甲', '大'])
        self.assertEqual(result['status'], 'PARTIAL')
        self.assertEqual([entry['voucher_id'] for entry in result['issued']], ['甲'])
        self.assertEqual(result['unissued'],
                         [dict(contract_id='大', reason='INSUFFICIENT_SUPPORT')])
        with self.assertRaisesRegex(Rejected, 'unknown contract'):
            self.issue(scene, show(self.db, scene)['version'], ['missing'])

    def test_second_issue_of_same_contract_is_rejected(self):
        scene = 'once'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('甲', 1, 1, 10))
        first = self.report_tick(scene, 1, 2)
        self.issue(scene, first['version'], ['甲'])
        with self.assertRaisesRegex(Rejected, 'already issued'):
            self.issue(scene, show(self.db, scene)['version'], ['甲'])

    def test_cover_query_and_cli_shapes(self):
        scene = 'query'
        submit(self.db, 'seed', dict(fixture('demand-step', '01-seed'), scene_id=scene, event_id='seed'))
        self.register(scene, 1, terms('甲', 1, 1, 10))
        query = submit(self.db, 'cover', dict(scene_id=scene, event_id='cover-1',
                                              expected_version=2, action='query'))
        self.assertEqual(query['status'], 'QUERIED')
        self.assertEqual(query['totals']['contracts'], 1)
        self.assertEqual(submit(self.db, 'cover', dict(scene_id=scene, event_id='cover-1',
                                                       expected_version=2, action='query')),
                         query)
        submit(self.db, 'seed', dict(fixture('regulate-alone', '01-seed'), scene_id='cover-only',
                                     event_id='seed'))
        with self.assertRaisesRegex(Rejected, 'custody subsystem'):
            submit(self.db, 'cover', dict(scene_id='cover-only', event_id='cover',
                                          expected_version=1, action='query'))
