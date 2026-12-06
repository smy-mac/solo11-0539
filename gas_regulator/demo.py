"""Run the checked-in synthetic cases through the ordinary event service."""
import sqlite3
from pathlib import Path

from .audit import audit, difference
from .inputs import Rejected, load
from .service import show, submit


JOINT_CASES = ('demand-step', 'freeze-reset', 'meter-recovery', 'staging-batch')
CASES = JOINT_CASES + ('regulate-alone', 'odor-normal', 'odor-failure', 'custody-alone')
FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures'


def subset(actual, expected):
    if isinstance(actual, dict) and isinstance(expected, dict):
        return {key: subset(actual[key], value) for key, value in expected.items() if key in actual}
    return actual


def run_case(db, case):
    # Rejected events leave no request rows, so a rerun cannot replay them;
    # clear any prior copy of this scene and rebuild it deterministically.
    db.execute('PRAGMA foreign_keys=OFF')
    for table in ('requests', 'adjustments', 'qualifications', 'readings', 'delivery_evidence',
                  'pickups', 'batch_members', 'batches', 'staging', 'odor_steps', 'branch_steps',
                  'regulation', 'retention', 'pumps', 'meters', 'branches', 'scenes'):
        db.execute(f'DELETE FROM {table} WHERE scene=?', (case,))
    db.execute('PRAGMA foreign_keys=ON')
    directory = FIXTURES / case
    events = []
    for action in load(directory / 'case.json'):
        command = action['command']
        payload = load(directory / action['file'])
        if 'reject' in action:
            try:
                submit(db, command, payload)
            except Rejected as exc:
                if action['reject'] in str(exc):
                    events.append(dict(event_id=payload['event_id'], status='REJECTED', reasons=[str(exc)]))
                    continue
                # On rerun, format errors still precede version checks.
                raise
            raise RuntimeError(f'{case}: invalid fixture was accepted')
        interrupt = action.get('interrupt')
        if interrupt:
            before = show(db, case)

            def checkpoint(stage):
                if stage == interrupt:
                    raise sqlite3.OperationalError('demo interruption')

            try:
                submit(db, command, payload, checkpoint)
            except sqlite3.OperationalError as exc:
                if str(exc) != 'demo interruption' or show(db, case) != before:
                    raise
        receipt = submit(db, command, payload)
        expected = action['expected']
        mismatch = difference(expected, subset(receipt, expected), action['file'])
        if mismatch or submit(db, command, payload) != receipt:
            raise RuntimeError(f'{case}: {mismatch or "retry receipt changed"}')
        events.append(receipt)
    verification = audit(db, case, show(db, case)['version'])
    if verification['status'] != 'VERIFIED':
        raise RuntimeError(f'{case}: {verification}')
    return dict(case=case, status='VERIFIED', assertions=len(events), events=events,
                totals=verification['totals'])
