"""SQLite setup and shared transaction primitives."""
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .inputs import Rejected


SCHEMA_VERSION = 2


def pack(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'))


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def initialize(db):
    with transaction(db):
        version = db.execute('PRAGMA user_version').fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version == 1 and db.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone():
            statement = ''
            for line in Path(__file__).with_name('dispatch_schema.sql').read_text(encoding='utf-8').splitlines():
                statement += line + '\n'
                if sqlite3.complete_statement(statement):
                    db.execute(statement)
                    statement = ''
            if statement.strip():
                raise sqlite3.OperationalError('incomplete dispatch schema statement')
            db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
            return
        if version != 0 or db.execute('SELECT name FROM sqlite_master LIMIT 1').fetchone():
            raise Rejected(f'unknown database schema version {version}')
        statement = ''
        for line in Path(__file__).with_name('schema.sql').read_text(encoding='utf-8').splitlines():
            statement += line + '\n'
            if sqlite3.complete_statement(statement):
                db.execute(statement)
                statement = ''
        if statement.strip():
            raise sqlite3.OperationalError('incomplete schema statement')
        db.execute(f'PRAGMA user_version={SCHEMA_VERSION}')


def require_schema(db):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version != SCHEMA_VERSION:
        raise Rejected(f'uninitialized or unknown database schema version {version}')


@contextmanager
def transaction(db, *, write=True):
    db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def scene_row(db, scene):
    row = db.execute('SELECT * FROM scenes WHERE scene=?', (scene,)).fetchone()
    if row is None:
        raise Rejected('unknown scene')
    if row['model_version'] != 1:
        raise Rejected(f'unknown model version {row["model_version"]}')
    return row
