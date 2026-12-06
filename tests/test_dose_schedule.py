import json
import tempfile
import unittest
from contextlib import closing
from fractions import Fraction as F
from pathlib import Path

from gas_regulator.audit import audit
from gas_regulator.inputs import Rejected
from gas_regulator.service import show, submit
from gas_regulator.storage import connect, initialize


def branch():
    return dict(inlet_pressure=300, inlet_temperature=310, ambient_temperature=290,
                heat=0, reset=False)


def branches():
    return dict(A=branch(), B=branch())


def reading(standard):
    return dict(volume=str(F(standard) / 2), pressure=200, temperature=300, trusted=True)


def expected(demand, refill=0, standard=None):
    return dict(demand=demand, branches=branches(), pump=dict(action='hold'), refill=refill,
                reading=reading(demand if standard is None else standard))


def tick_spec(min_volume, draws, expect):
    return dict(min_volume=min_volume, draws=draws, expected=expect)


def seed(scene, inventory, retained=20):
    return dict(scene_id=scene, event_id='seed', expected_version=0, mode='joint',
                model_version=1, inventory=inventory, retained=retained)


def booking(command, scene, version, ticks, event_id=None):
    return dict(scene_id=scene, event_id=event_id or command, expected_version=version, ticks=ticks)


def report(scene, version, tick, demand, refill=0, standard=None, event_id=None):
    return dict(scene_id=scene, event_id=event_id or f'tick-{tick}', expected_version=version,
                tick=tick, demand=demand, branches=branches(), pump=dict(action='hold'),
                refill=refill, reading=reading(demand if standard is None else standard))


class DoseSchedule(unittest.TestCase):
    """Supply-order intake, per-order reporting, extension and report changes.

    The default gear rule picks the smallest feasible draw tick by tick
    (odorant-saving). In test_saving_default_leaves_room_for_late_extension the
    first tick therefore draws 15/2 mL instead of the centered 10 mL: tick two
    rides the 3/2 mg/Sm3 qualification floor with no concentration margin, and
    in exchange the tank keeps 25/2 mL, which is exactly what the late 15 Sm3
    append needs for its 45/4 mL gear. The centered choice would have kept the
    concentration mid-range but could only have kept the original order.
    """

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db = self.enterContext(closing(connect(Path(directory) / 'test.sqlite')))
        initialize(self.db)

    def row(self, sql, params=()):
        return tuple(self.db.execute(sql, params).fetchone())

    def test_full_tank_order_requires_the_largest_gear(self):
        scene = 'orders-full'
        submit(self.db, 'seed', seed(scene, 100))
        ticks = [tick_spec(10, ['15/2', '10'], expected(10)),
                 tick_spec(10, [0], expected(10, refill=12))]
        with self.assertRaisesRegex(Rejected, 'no feasible'):
            submit(self.db, 'book', booking('book', scene, 1, ticks, event_id='book-short'))
        state = show(self.db, scene)
        self.assertEqual((state['version'], state['next_tick']), (1, 1))
        self.assertNotIn('order', state)
        self.assertEqual(self.row('SELECT COUNT(*) FROM requests'), (1,))
        ticks[0]['draws'].append('25/2')
        booked = submit(self.db, 'book', booking('book', scene, 1, ticks))
        self.assertEqual(booked['status'], 'OPEN')
        self.assertEqual(booked['next_tick'], 1)
        self.assertEqual(booked['order']['planned'], ['25/2', '0'])
        self.assertEqual(booked['order']['pending_tick'], 1)
        self.assertEqual(booked['order']['executed'], [])
        self.assertEqual(self.row('SELECT COUNT(*) FROM odor_steps'), (0,))
        first = submit(self.db, 'tick', report(scene, 2, 1, 10))
        self.assertEqual(first['odorize']['draw'], '25/2')
        self.assertEqual(first['odorize']['pump_after']['inventory'], '175/2')
        self.assertEqual(first['custody']['status'], 'ELIGIBLE')
        self.assertEqual(first['order']['executed'], ['25/2'])
        self.assertEqual(first['order']['pending_tick'], 2)
        second = submit(self.db, 'tick', report(scene, 3, 2, 10, refill=12))
        self.assertEqual(second['odorize']['refill'], '12')
        self.assertEqual(second['odorize']['draw'], '0')
        self.assertEqual(second['odorize']['pump_after']['inventory'], '199/2')
        self.assertEqual(second['odorize']['concentration'], '5/2')
        self.assertEqual(second['custody']['status'], 'ELIGIBLE')
        self.assertEqual(second['order']['status'], 'COMPLETED')
        self.assertIsNone(second['order']['pending_tick'])
        self.assertEqual(second['order']['executed'], ['25/2', '0'])
        data, = self.row('SELECT data FROM odor_steps WHERE scene=? AND tick=2', (scene,))
        entry = json.loads(data)
        self.assertEqual((entry['refill'], entry['pump_after']['inventory'],
                          entry['concentration']), ('12', '199/2', '5/2'))
        self.assertEqual(audit(self.db, scene, 4)['status'], 'VERIFIED')

    def test_completed_order_can_be_followed_by_a_new_booking(self):
        scene = 'orders-rebook'
        submit(self.db, 'seed', seed(scene, 100))
        submit(self.db, 'book', booking('book', scene, 1, [tick_spec(10, [10], expected(10))]))
        first = submit(self.db, 'tick', report(scene, 2, 1, 10))
        self.assertEqual(first['order']['status'], 'COMPLETED')
        again = submit(self.db, 'book', booking('book', scene, 3,
                                                [tick_spec(10, [10], expected(10))],
                                                event_id='book-2'))
        self.assertEqual(again['order']['first_tick'], 2)
        self.assertEqual(again['order']['pending_tick'], 2)
        second = submit(self.db, 'tick', report(scene, 4, 2, 10))
        self.assertEqual(second['order']['status'], 'COMPLETED')

    def test_saving_default_leaves_room_for_late_extension(self):
        scene = 'orders-extend'
        submit(self.db, 'seed', seed(scene, 20))
        ticks = [tick_spec(10, ['15/2', '10'], expected(10)), tick_spec(10, [0], expected(10))]
        booked = submit(self.db, 'book', booking('book', scene, 1, ticks))
        self.assertEqual(booked['order']['planned'], ['15/2', '0'])
        first = submit(self.db, 'tick', report(scene, 2, 1, 10))
        self.assertEqual(first['odorize']['draw'], '15/2')
        self.assertEqual(first['odorize']['pump_after']['inventory'], '25/2')
        self.assertEqual(first['order']['executed'], ['15/2'])
        extension = [tick_spec(10, [0, '45/4'], expected(10)), tick_spec(15, [0], expected(15))]
        extended = submit(self.db, 'extend', booking('extend', scene, 3, extension))
        self.assertEqual(extended['status'], 'OPEN')
        self.assertEqual(extended['order']['executed'], ['15/2'])
        self.assertEqual(extended['order']['planned'], ['45/4', '0'])
        self.assertEqual(extended['order']['pending_tick'], 2)
        second = submit(self.db, 'tick', report(scene, 4, 2, 10))
        self.assertEqual(second['odorize']['draw'], '45/4')
        self.assertEqual(second['odorize']['pump_after']['inventory'], '5/4')
        self.assertEqual(second['odorize']['concentration'], '3/2')
        third = submit(self.db, 'tick', report(scene, 5, 3, 15))
        self.assertEqual(third['odorize']['concentration'], '3/2')
        self.assertEqual(third['custody']['accepted'], '15')
        self.assertEqual(third['custody']['amount'], '45')
        self.assertEqual(third['order']['status'], 'COMPLETED')
        self.assertEqual(third['order']['executed'], ['15/2', '45/4', '0'])
        self.assertEqual(submit(self.db, 'book', booking('book', scene, 1, ticks)), booked)
        self.assertEqual(submit(self.db, 'extend', booking('extend', scene, 3, extension)),
                         extended)
        conflict = booking('book', scene, 1, [tick_spec(10, ['10'], expected(10)),
                                              tick_spec(10, [0], expected(10))])
        with self.assertRaisesRegex(Rejected, 'event key'):
            submit(self.db, 'book', conflict)
        self.assertEqual(audit(self.db, scene, 6)['status'], 'VERIFIED')

    def test_middle_gear_can_only_keep_the_original_order(self):
        scene = 'orders-middle'
        submit(self.db, 'seed', seed(scene, 20))
        ticks = [tick_spec(10, ['10'], expected(10)), tick_spec(10, [0], expected(10))]
        submit(self.db, 'book', booking('book', scene, 1, ticks))
        first = submit(self.db, 'tick', report(scene, 2, 1, 10))
        self.assertEqual(first['odorize']['draw'], '10')
        self.assertEqual(first['odorize']['pump_after']['inventory'], '10')
        extension = [tick_spec(10, [0, '45/4'], expected(10)), tick_spec(15, [0], expected(15))]
        with self.assertRaisesRegex(Rejected, 'no feasible'):
            submit(self.db, 'extend', booking('extend', scene, 3, extension))
        state = show(self.db, scene)
        self.assertEqual(state['version'], 3)
        self.assertEqual(state['order']['pending_tick'], 2)
        self.assertEqual(state['order']['planned'], ['0'])
        second = submit(self.db, 'tick', report(scene, 3, 2, 10))
        self.assertEqual(second['odorize']['concentration'], '2')
        self.assertEqual(second['order']['status'], 'COMPLETED')

    def test_report_change_is_blocked_when_concentration_would_drop(self):
        scene = 'orders-report'
        submit(self.db, 'seed', seed(scene, 20))
        ticks = [tick_spec(10, ['15/2', '10'], expected(10)), tick_spec(10, [0], expected(10))]
        submit(self.db, 'book', booking('book', scene, 1, ticks))
        submit(self.db, 'tick', report(scene, 2, 1, 10))
        with self.assertRaisesRegex(Rejected, 'open order'):
            submit(self.db, 'tick', report(scene, 3, 2, 12, refill=5))
        state = show(self.db, scene)
        self.assertEqual((state['version'], state['next_tick']), (3, 2))
        self.assertEqual(state['order']['pending_tick'], 2)
        self.assertEqual(state['order']['executed'], ['15/2'])
        self.assertEqual(self.row('SELECT COUNT(*) FROM odor_steps'), (1,))
        self.assertEqual(self.row('SELECT COUNT(*) FROM readings'), (1,))
        self.assertEqual(self.row('SELECT COUNT(*) FROM requests'), (3,))
        self.assertEqual(self.row('SELECT mass FROM retention'), ('15',))
        self.assertEqual(json.loads(self.row('SELECT data FROM pumps')[0])['inventory'], '25/2')
        second = submit(self.db, 'tick', report(scene, 3, 2, 10, event_id='tick-2-retry'))
        self.assertEqual(second['odorize']['concentration'], '3/2')
        self.assertEqual(second['custody']['status'], 'ELIGIBLE')
        self.assertEqual(second['order']['status'], 'COMPLETED')

    def test_report_change_is_accepted_when_the_draw_supports_it(self):
        scene = 'orders-report-up'
        submit(self.db, 'seed', seed(scene, 20))
        ticks = [tick_spec(10, ['10'], expected(10)), tick_spec(10, [0], expected(10))]
        submit(self.db, 'book', booking('book', scene, 1, ticks))
        submit(self.db, 'tick', report(scene, 2, 1, 10))
        second = submit(self.db, 'tick', report(scene, 3, 2, 12))
        self.assertEqual(second['odorize']['concentration'], '5/3')
        self.assertEqual(second['custody']['accepted'], '12')
        self.assertEqual(second['order']['status'], 'COMPLETED')

    def test_order_preconditions_and_payload_shape(self):
        submit(self.db, 'seed', dict(scene_id='plain-regulate', event_id='seed',
                                     expected_version=0, mode='regulate', model_version=1))
        with self.assertRaisesRegex(Rejected, 'joint'):
            submit(self.db, 'book', booking('book', 'plain-regulate', 1,
                                            [tick_spec(10, [10], expected(10))]))
        scene = 'orders-validation'
        submit(self.db, 'seed', seed(scene, 100))
        with self.assertRaisesRegex(Rejected, 'no open order'):
            submit(self.db, 'extend', booking('extend', scene, 1,
                                              [tick_spec(10, [0], expected(10))]))
        three = [tick_spec(10, ['10'], expected(10)), tick_spec(10, ['10'], expected(10)),
                 tick_spec(10, [0], expected(10))]
        submit(self.db, 'book', booking('book', scene, 1, three))
        with self.assertRaisesRegex(Rejected, 'already'):
            submit(self.db, 'book', booking('book', scene, 2, three, event_id='book-again'))
        with self.assertRaisesRegex(Rejected, 'append'):
            submit(self.db, 'extend', booking('extend', scene, 2, three, event_id='extend-flat'))
        submit(self.db, 'tick', report(scene, 2, 1, 10))
        six = [tick_spec(10, [0], expected(10)) for _ in range(6)]
        with self.assertRaisesRegex(Rejected, 'six'):
            submit(self.db, 'extend', booking('extend', scene, 3, six, event_id='extend-long'))
        for ticks in ([tick_spec(10, [], expected(10))],
                      [tick_spec(10, ['10', '20/2'], expected(10))],
                      [tick_spec(21, [10], expected(10))],
                      [tick_spec(10, [10], expected(10))] * 7):
            with self.subTest(ticks=ticks), self.assertRaises(Rejected):
                submit(self.db, 'book', booking('book', scene, 3, ticks, event_id='bad'))
        incomplete = tick_spec(10, [10], expected(10))
        del incomplete['expected']['reading']
        with self.assertRaises(Rejected):
            submit(self.db, 'book', booking('book', scene, 3, [incomplete], event_id='bad'))
        self.assertEqual(show(self.db, scene)['version'], 3)

    def test_joint_ticks_without_an_order_run_as_before(self):
        scene = 'orders-plain'
        submit(self.db, 'seed', seed(scene, 100))
        receipt = submit(self.db, 'tick', report(scene, 1, 1, 10))
        self.assertEqual(receipt['odorize']['draw'], '10')
        self.assertNotIn('order', receipt)
        self.assertNotIn('order', show(self.db, scene))


if __name__ == '__main__':
    unittest.main()
