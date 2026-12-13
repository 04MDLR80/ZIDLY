"""Lot B : migrations numérotées, rejouables, atomiques, protégées contre un retour de code."""
import os
import sqlite3
import subprocess
import sys

import pytest

from test_flows import DB_PATH  # noqa: F401  (base de test isolée, jamais Neon)
import app as zidly
import migrations

ALL = [version for version, _, _ in migrations.MIGRATIONS]


def connect(path):
    c = sqlite3.connect(path, isolation_level=None)
    c.execute('PRAGMA foreign_keys=ON')
    return c


def columns(c, table):
    return {row[1] for row in c.execute(f'PRAGMA table_info({table})')}


def versions(c):
    return [row[0] for row in c.execute('SELECT version FROM schema_migrations ORDER BY version')]


def test_fresh_database_gets_every_migration_once(tmp_path):
    c = connect(tmp_path / 'neuve.sqlite3')
    assert migrations.migrate(c, postgres=False) == ALL
    assert versions(c) == ALL
    assert {'ledger_items', 'reversals', 'subscriptions', 'subscription_payments', 'auth_rate_limits'} <= {
        r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'idempotency_key', 'reward_name'} <= columns(c, 'ledger')
    assert {'price_centimes', 'active', 'image_jpeg', 'description'} <= columns(c, 'dishes')
    assert migrations.migrate(c, postgres=False) == []   # redémarrage : rien à faire
    assert versions(c) == ALL


def test_existing_1_1_database_is_adopted_without_touching_data(tmp_path):
    # Base de production créée avant ce système : schéma 1.1 complet, sans table de versions.
    path = tmp_path / 'production-1-1.sqlite3'
    c = connect(path)
    migrations.schema_1_1(migrations.Schema(c, postgres=False))
    c.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES('A','a@x','h','merchant','2026-01-01')")
    c.execute("INSERT INTO businesses(name,slug,created_at,brand_color) VALUES('B','b','2026-01-01','#123456')")
    c.execute("INSERT INTO customers(business_id,name,card_code,points,lifetime_points,created_at) VALUES(1,'C','ZDL-AAAA0001',7,7,'2026-01-01')")
    c.execute("INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,created_at) VALUES(1,1,1,'earn',7,'2026-01-01')")
    before = [tuple(r) for r in c.execute('SELECT * FROM ledger')], [tuple(r) for r in c.execute('SELECT * FROM customers')]
    assert migrations.migrate(c, postgres=False) == ALL
    after_ledger = [tuple(r)[:len(before[0][0])] for r in c.execute('SELECT * FROM ledger')]
    assert after_ledger == before[0]
    assert [tuple(r) for r in c.execute('SELECT * FROM customers')] == before[1]
    assert c.execute('SELECT brand_color FROM businesses').fetchone()[0] == '#123456'


def test_failed_migration_changes_nothing(tmp_path):
    c = connect(tmp_path / 'echec.sqlite3')
    migrations.migrate(c, postgres=False)

    def broken(s):
        s.add_column('ledger', 'colonne_test', 'TEXT')
        raise RuntimeError('panne au milieu de la migration')

    with pytest.raises(RuntimeError):
        migrations.migrate(c, postgres=False, migrations=migrations.MIGRATIONS + [(migrations.LATEST + 1, 'Essai', broken)])
    assert 'colonne_test' not in columns(c, 'ledger')
    assert versions(c) == ALL


def test_code_older_than_database_refuses_to_start(tmp_path, monkeypatch):
    path = tmp_path / 'recente.sqlite3'
    c = connect(path)
    migrations.migrate(c, postgres=False)
    c.execute("INSERT INTO schema_migrations VALUES(99, 'Version future', '2030-01-01 00:00:00 UTC')")
    with pytest.raises(migrations.SchemaTooNew, match='version 99'):
        migrations.migrate(c, postgres=False)
    monkeypatch.setattr(zidly, 'DB_PATH', path)
    with pytest.raises(migrations.SchemaTooNew):
        zidly.init_db()


def test_status_is_read_only(tmp_path):
    c = connect(tmp_path / 'etat.sqlite3')
    assert [applied for _, _, applied in migrations.status(c, postgres=False)] == [None] * len(ALL)
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone()
    migrations.migrate(c, postgres=False)
    assert all(applied for _, _, applied in migrations.status(c, postgres=False))


def test_status_command_line(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != 'DATABASE_URL'}
    env['ZIDLY_DB_PATH'] = str(tmp_path / 'cli.sqlite3')
    env['PYTHONIOENCODING'] = 'utf-8'  # sinon Windows écrit en cp1252 hors PowerShell
    out = subprocess.run([sys.executable, 'app.py', '--migrations'], cwd=zidly.ROOT, env=env,
                         capture_output=True, text=True, encoding='utf-8', timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.count('EN ATTENTE') == len(migrations.MIGRATIONS)


class RecordingConnection:
    """Enregistre le SQL envoyé pour PostgreSQL, sans serveur."""
    def __init__(self):
        self.sql = []

    def execute(self, sql, params=()):
        self.sql.append(' '.join(sql.split()))
        return self


def test_postgres_dialect():
    c = RecordingConnection()
    for _, _, step in migrations.MIGRATIONS:
        step(migrations.Schema(c, postgres=True))
    sql = '\n'.join(c.sql)
    assert 'AUTOINCREMENT' not in sql and 'PRAGMA' not in sql and 'BLOB' not in sql
    assert 'id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY' in sql
    assert 'CREATE TABLE IF NOT EXISTS subscription_payments (id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY' in sql
    assert 'ALTER TABLE dishes ADD COLUMN IF NOT EXISTS image_jpeg BYTEA' in sql
    assert 'ALTER TABLE businesses ADD COLUMN IF NOT EXISTS logo_png BYTEA' in sql
    # Rejouable : IF NOT EXISTS, OR REPLACE, ou déclencheur supprimé puis recréé.
    for i, s in enumerate(c.sql):
        assert ('IF NOT EXISTS' in s or s.startswith(('CREATE OR REPLACE FUNCTION', 'DROP TRIGGER IF EXISTS'))
                or (s.startswith('CREATE TRIGGER') and c.sql[i - 1].startswith('DROP TRIGGER IF EXISTS'))), s
    assert 'BEFORE UPDATE OR DELETE ON ledger FOR EACH ROW' in sql and 'BEFORE TRUNCATE ON reversals' in sql
