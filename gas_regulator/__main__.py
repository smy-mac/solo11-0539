"""Offline JSON command line."""
import argparse
import json
import sqlite3
from contextlib import closing

from . import audit, demo, dispatch, inputs, service, storage


def parser():
    cli = argparse.ArgumentParser(prog='gas_regulator')
    cli.add_argument('--db', required=True)
    commands = cli.add_subparsers(dest='command', required=True)
    commands.add_parser('init')
    for command in ('seed', 'tick'):
        commands.add_parser(command).add_argument('--file', required=True)
    for command in ('regulate', 'odorize', 'custody'):
        domain = commands.add_parser(command).add_subparsers(dest='verb', required=True)
        domain.add_parser('apply').add_argument('--file', required=True)
    commands.add_parser('dispatch').add_argument('--file', required=True)
    receipt_cli = commands.add_parser('dispatch-receipt')
    receipt_cli.add_argument('--event', required=True)
    dispatch_audit_cli = commands.add_parser('dispatch-audit')
    dispatch_audit_cli.add_argument('--event')
    commands.add_parser('show').add_argument('--scene', required=True)
    audit_cli = commands.add_parser('audit')
    audit_cli.add_argument('--scene', required=True)
    audit_cli.add_argument('--revision', required=True, type=int)
    commands.add_parser('demo').add_argument('--case', choices=('all', *demo.CASES), required=True)
    return cli


def execute(db, args):
    command = args.command
    if command == 'init':
        storage.initialize(db)
        return dict(status='INITIALIZED', schema_version=storage.SCHEMA_VERSION)
    if command == 'demo':
        storage.initialize(db)
        cases = demo.JOINT_CASES if args.case == 'all' else (args.case,)
        return dict(status='VERIFIED', cases=[demo.run_case(db, case) for case in cases])
    if command == 'show':
        return service.show(db, args.scene)
    if command == 'dispatch':
        try:
            payload = inputs.load(args.file)
        except OSError as exc:
            raise inputs.Rejected(str(exc)) from exc
        return dispatch.dispatch(db, payload)
    if command == 'dispatch-receipt':
        return dict(receipt=dispatch.dispatch_receipt(db, args.event),
                    entries=dispatch.dispatch_entries(db, args.event))
    if command == 'dispatch-audit':
        return audit.dispatch_audit(db, args.event)
    if command == 'audit':
        return audit.audit(db, args.scene, args.revision)
    try:
        payload = inputs.load(args.file)
    except OSError as exc:
        raise inputs.Rejected(str(exc)) from exc
    return service.submit(db, command, payload)


def main(argv=None):
    args = parser().parse_args(argv)
    code = 0
    try:
        with closing(storage.connect(args.db)) as db:
            result = execute(db, args)
        if result.get('status') == 'MISMATCH':
            code = 5
    except ValueError as exc:
        code, result = 2, dict(status='REJECTED', reasons=[str(exc)])
    except (OSError, sqlite3.Error) as exc:
        code, result = 4, dict(status='STORAGE_ERROR', reasons=[str(exc)])
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
