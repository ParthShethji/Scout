from __future__ import annotations
import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / '.env', override=False)


def dumps(value):
    return json.dumps(value, separators=(',', ':'), sort_keys=True)


def loads(value):
    return json.loads(value) if isinstance(value, str) else value


class Connection:
    def __init__(self, raw):
        self.raw = raw

    def execute(self, query, params=()):
        return self.raw.execute(query.replace('?', '%s'), params)

    def executemany(self, query, rows):
        with self.raw.cursor() as cursor:
            cursor.executemany(query.replace('?', '%s'), rows)

    def one(self, query, params=()):
        row = self.execute(query, params).fetchone()
        return dict(row) if row is not None else None

    def all(self, query, params=()):
        return [dict(row) for row in self.execute(query, params).fetchall()]


class Database:
    def __init__(self, url=None, *, schema='marketplace'):
        self.url = url if url is not None else os.environ.get('DATABASE_URL', '')
        if not self.url or not self.url.strip():
            raise ValueError('DATABASE_URL is required. Set the Supabase PostgreSQL connection URI in .env.')
        if not self.url.startswith(('postgresql://', 'postgres://')):
            raise ValueError('DATABASE_URL must be a PostgreSQL URI. Local database fallbacks are not supported.')
        if schema != 'marketplace' and not re.fullmatch(r'marketplace_test_[a-f0-9]{32}', schema):
            raise ValueError('Invalid database schema')
        self.schema = schema
        self.lock_id = 726391 if schema == 'marketplace' else int(hashlib.sha256(schema.encode()).hexdigest()[:15], 16)

    def connect(self):
        raw = psycopg.connect(self.url, row_factory=dict_row, connect_timeout=10)
        try:
            raw.execute(sql.SQL('SET search_path TO {}, public, extensions').format(sql.Identifier(self.schema)))
            raw.commit()
            return raw
        except Exception:
            raw.close()
            raise

    @contextmanager
    def tx(self):
        with self.connect() as raw:
            # Keep competing accept/settlement actions serialized within this schema.
            raw.execute('SELECT pg_advisory_xact_lock(%s)', (self.lock_id,))
            yield Connection(raw)

    @contextmanager
    def durable_tx(self):
        """Short separate autocommit connection, no advisory lock: writes survive a rollback of the caller's
        transaction. Only for idempotent stripe_objects inserts (ON CONFLICT DO NOTHING)."""
        raw = self.connect()
        try:
            raw.autocommit = True
            yield Connection(raw)
        finally:
            raw.close()

    def initialize(self):
        snapshot = (ROOT / 'schema.sql').read_text()
        snapshot += '\n' + (ROOT / 'basket_schema.sql').read_text()
        for migration in ('002_stripe.sql', '003_payout_mode.sql'):
            snapshot += '\n' + (ROOT / 'migrations' / migration).read_text()
        if self.schema != 'marketplace':
            snapshot = re.sub(r'\bmarketplace\b', self.schema, snapshot)
        with self.connect() as raw:
            raw.execute(snapshot)


@contextmanager
def isolated_database():
    """Cloud-only scratch schema. Never reset or delete the application schema."""
    db = Database(schema='marketplace_test_' + uuid4().hex)
    created = False
    try:
        with db.connect() as raw:
            # No IF NOT EXISTS: never adopt and later delete someone else's schema.
            raw.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(db.schema)))
        created = True
        db.initialize()
        yield db
    finally:
        if created:
            with db.connect() as raw:
                raw.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(db.schema)))


def event(conn, aggregate_id, kind, payload, now):
    event_id = str(uuid4())
    conn.execute('INSERT INTO events VALUES (?,?,?,?,?)', (event_id, aggregate_id, kind, dumps(payload), now.isoformat()))
    return event_id
