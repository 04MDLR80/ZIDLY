"""Lot C : registre de points v2 (soldes, annulations chiffrées, registre non modifiable,
rapprochement, concurrence)."""
import os
import re
import sqlite3
import subprocess
import sys
import threading
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from test_flows import app, DB_PATH, csrf, signin
import app as zidly
import migrations


def db():
    return sqlite3.connect(DB_PATH)


def new_customer(owner, name=None):
    token = csrf(owner.get('/business/1/cashier'))
    name = name or 'Registre ' + uuid4().hex[:8]
    owner.post('/business/1/customers/new', data={'csrf': token, 'name': name, 'phone': ''})
    with db() as c:
        return c.execute('SELECT id FROM customers WHERE name=?', (name,)).fetchone()[0]


def earn(client, cid, amount='100'):
    token = csrf(client.get(f'/business/1/cashier?cid={cid}'))
    return client.post('/business/1/earn', data={'csrf': token, 'customer_id': cid, 'amount': amount,
                                                  'receipt_ref': 'R-' + uuid4().hex[:10]}, follow_redirects=False)


def redeem(client, cid, rid):
    page = client.get(f'/business/1/cashier?cid={cid}')
    key = re.search(r'name="key" value="([^"]+)"', page.text).group(1)
    return client.post('/business/1/redeem', data={'csrf': csrf(page), 'customer_id': cid, 'reward_id': rid, 'key': key},
                       follow_redirects=False)


def reward_id(cost=15):
    with db() as c:
        return c.execute('SELECT id FROM rewards WHERE business_id=1 AND cost=?', (cost,)).fetchone()[0]


def anomalies_for(cid):
    with zidly.connection() as c:
        return [a for a in zidly.reconcile(c, 1) if a['id'] == cid]


def test_every_movement_records_balance_before_and_after():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        cid = new_customer(owner)
        assert earn(owner, cid, '200').status_code == 303          # +20
        assert redeem(owner, cid, reward_id(15)).status_code == 303  # -15
        assert earn(owner, cid, '50').status_code == 303            # +5
        with db() as c:
            rows = c.execute('SELECT id, points_delta, balance_before, balance_after FROM ledger '
                             'WHERE customer_id=? ORDER BY id', (cid,)).fetchall()
        assert [(d, b, a) for _, d, b, a in rows] == [(20, 0, 20), (-15, 20, 5), (5, 5, 10)]
        # Annulation de l'échange : opération compensatrice chiffrée, l'original reste intact.
        token = csrf(owner.get('/business/1/transactions'))
        owner.post(f'/business/1/transactions/{rows[1][0]}/reverse', data={'csrf': token, 'reason': 'Erreur de récompense'})
        with db() as c:
            reversal = c.execute('SELECT points_delta, balance_before, balance_after FROM reversals WHERE ledger_id=?',
                                 (rows[1][0],)).fetchone()
            original = c.execute('SELECT points_delta, balance_after FROM ledger WHERE id=?', (rows[1][0],)).fetchone()
            balance = c.execute('SELECT points, lifetime_points FROM customers WHERE id=?', (cid,)).fetchone()
        assert reversal == (15, 10, 25) and original == (-15, 5) and balance == (25, 25)
        assert anomalies_for(cid) == []
        page = owner.get(f'/business/1/customers/{cid}').text
        assert 'Solde après' in page and '25 après annulation' in page


def test_database_refuses_to_edit_or_delete_the_ledger(tmp_path):
    # Base dédiée : une vente avec un produit, puis son annulation.
    c = sqlite3.connect(tmp_path / 'registre.sqlite3', isolation_level=None)
    migrations.migrate(c, postgres=False)
    c.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES('A','a@x','h','merchant','2026-01-01')")
    c.execute("INSERT INTO businesses(name,slug,created_at) VALUES('B','b','2026-01-01')")
    c.execute("INSERT INTO customers(business_id,name,card_code,created_at) VALUES(1,'C','ZDL-AAAA0001','2026-01-01')")
    c.execute("INSERT INTO dishes(business_id,name,points) VALUES(1,'Pizza',4)")
    c.execute("INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,balance_before,balance_after,created_at) "
              "VALUES(1,1,1,'earn',4,0,4,'2026-01-01')")
    c.execute("INSERT INTO ledger_items VALUES(1,1,1,'Pizza',3000,4,4)")
    c.execute("INSERT INTO reversals(ledger_id,actor_user_id,reason,created_at,points_delta,balance_before,balance_after) "
              "VALUES(1,1,'Erreur','2026-01-02',-4,4,0)")
    for sql in ('UPDATE ledger SET points_delta=1000', 'DELETE FROM ledger',
                "UPDATE ledger_items SET name='Autre'", 'DELETE FROM ledger_items',
                "UPDATE reversals SET reason='Autre'", 'DELETE FROM reversals'):
        with pytest.raises(sqlite3.IntegrityError, match='registre des points ne se modifie pas'):
            c.execute(sql)
    assert c.execute('SELECT points_delta FROM ledger').fetchone()[0] == 4
    # Une annulation qui ne compense pas exactement l'opération d'origine est refusée.
    c.execute("INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,balance_before,balance_after,created_at) "
              "VALUES(1,1,1,'earn',10,0,10,'2026-01-03')")
    with pytest.raises(sqlite3.IntegrityError, match='annulation incohérente'):
        c.execute("INSERT INTO reversals(ledger_id,actor_user_id,reason,created_at,points_delta,balance_before,balance_after) "
                  "VALUES(2,1,'Erreur','2026-01-04',-3,10,7)")


def test_database_refuses_inconsistent_operations():
    with db() as c:
        other = c.execute('SELECT id FROM customers WHERE business_id=2 LIMIT 1').fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match='opération incohérente'):
            # Client du commerce 2 dans une opération du commerce 1.
            c.execute("INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,created_at) "
                      "VALUES(1,?,1,'earn',5,'2026-01-01')", (other,))
        mine = c.execute('SELECT id FROM customers WHERE business_id=1 LIMIT 1').fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match='opération incohérente'):
            c.execute("INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,balance_before,"
                      "balance_after,created_at) VALUES(1,?,1,'earn',5,10,99,'2026-01-01')", (mine,))
        foreign_dish = c.execute("INSERT INTO dishes(business_id,name,points) VALUES(2,?,1)",
                                 ('Étranger ' + uuid4().hex[:6],)).lastrowid
        lid = c.execute('SELECT id FROM ledger WHERE business_id=1 LIMIT 1').fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match='produit étranger'):
            c.execute('INSERT INTO ledger_items VALUES(?,?,1,?,100,1,1)', (lid, foreign_dish, 'X'))


def test_reconciliation_detects_a_balance_changed_outside_the_ledger():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        cid = new_customer(owner)
        earn(owner, cid, '100')
    assert anomalies_for(cid) == []
    with db() as c:
        c.execute('UPDATE customers SET points=points+500 WHERE id=?', (cid,))
    [anomaly] = anomalies_for(cid)
    assert anomaly['points'] == anomaly['expected_points'] + 500
    with TestClient(app) as admin:
        signin(admin, 'admin@demo.zidly.local')
        page = admin.get('/admin/integrity')
        assert page.status_code == 200 and f'#{cid}' in page.text and 'ne correspond' in page.text
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        assert owner.get('/admin/integrity').status_code == 403


def test_reconcile_command_exit_code(tmp_path):
    path = tmp_path / 'controle.sqlite3'
    c = sqlite3.connect(path, isolation_level=None)
    migrations.migrate(c, postgres=False)
    c.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES('A','a@x','h','merchant','2026-01-01')")
    c.execute("INSERT INTO businesses(name,slug,created_at) VALUES('B','b','2026-01-01')")
    c.execute("INSERT INTO customers(business_id,name,card_code,points,lifetime_points,created_at) VALUES(1,'C','ZDL-AAAA0001',7,7,'2026-01-01')")
    c.execute("INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,balance_before,balance_after,created_at) "
              "VALUES(1,1,1,'earn',7,0,7,'2026-01-01')")
    env = {k: v for k, v in os.environ.items() if k != 'DATABASE_URL'}
    env['ZIDLY_DB_PATH'] = str(path)
    env['PYTHONIOENCODING'] = 'utf-8'  # sinon Windows écrit en cp1252 hors PowerShell
    run = lambda: subprocess.run([sys.executable, 'app.py', '--reconcile'], cwd=zidly.ROOT, env=env,
                                 capture_output=True, text=True, encoding='utf-8', timeout=60)
    ok = run()
    assert ok.returncode == 0 and '0 écart' in ok.stdout, ok.stderr
    c.execute('UPDATE customers SET points=3 WHERE id=1')
    bad = run()
    assert bad.returncode == 1 and 'solde 3 / registre 7' in bad.stdout


def test_concurrent_cashiers_keep_balance_and_ledger_in_step():
    # Le propriétaire et le caissier travaillent en même temps sur le même client :
    # achats et échanges simultanés, le solde final doit correspondre exactement au registre.
    with TestClient(app) as owner, TestClient(app) as cashier:
        signin(owner, 'snack@demo.zidly.local')
        signin(cashier, 'caisse@demo.zidly.local')
        cid = new_customer(owner)
        earn(owner, cid, '600')   # 60 points de départ
        rid = reward_id(15)
        results = []

        def work(client, action):
            res = earn(client, cid, '30') if action == 'earn' else redeem(client, cid, rid)
            results.append((action, res.status_code))

        threads = [threading.Thread(target=work, args=(client, action))
                   for client in (owner, cashier) for action in ('earn', 'redeem', 'earn', 'redeem', 'redeem')]
        for t in threads: t.start()
        for t in threads: t.join()
    assert all(code == 303 for _, code in results)
    with db() as c:
        points, lifetime = c.execute('SELECT points, lifetime_points FROM customers WHERE id=?', (cid,)).fetchone()
        rows = c.execute('SELECT points_delta, balance_before, balance_after FROM ledger WHERE customer_id=? ORDER BY id',
                         (cid,)).fetchall()
    assert points >= 0 and anomalies_for(cid) == []
    # Chaque opération part exactement du solde laissé par la précédente.
    for previous, current in zip(rows, rows[1:]):
        assert current[1] == previous[2]
    assert rows[-1][2] == points and lifetime == 60 + 3 * 4


def test_customer_cannot_change_any_balance():
    with TestClient(app) as consumer:
        signin(consumer, 'amina@demo.zidly.local')
        token = csrf(consumer.get('/wallet'))
        for path, data in [('/business/1/earn', {'customer_id': 1, 'amount': '1000', 'receipt_ref': 'X'}),
                           ('/business/1/redeem', {'customer_id': 1, 'reward_id': 1, 'key': uuid4().hex}),
                           ('/business/1/transactions/1/reverse', {'reason': 'Moi'})]:
            assert consumer.post(path, data={'csrf': token, **data}).status_code == 403
