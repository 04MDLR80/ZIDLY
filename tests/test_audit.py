"""Lot D : journal d'audit (qui, quoi, quand), non modifiable, isolé par commerce, sans données sensibles."""
import json
import re
import sqlite3
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from test_flows import app, DB_PATH, csrf, signin
import app as zidly
import migrations


def db():
    return sqlite3.connect(DB_PATH)


def last(action, business_id=None):
    with db() as c:
        c.row_factory = sqlite3.Row
        sql = 'SELECT * FROM audit_log WHERE action=?' + (' AND business_id=?' if business_id else '') + ' ORDER BY id DESC LIMIT 1'
        row = c.execute(sql, (action, business_id) if business_id else (action,)).fetchone()
    assert row, f'aucune entrée {action}'
    return dict(row, details=json.loads(row['details']) if row['details'] else {})


def count(action):
    with db() as c:
        return c.execute('SELECT COUNT(*) FROM audit_log WHERE action=?', (action,)).fetchone()[0]


def user_id(email):
    with db() as c:
        return c.execute('SELECT id FROM users WHERE email=?', (email,)).fetchone()[0]


def test_sensitive_actions_are_recorded_with_actor_and_business():
    owner_id = user_id('snack@demo.zidly.local')
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        assert last('auth.login')['actor_user_id'] == owner_id
        token = csrf(owner.get('/business/1/rewards'))
        name = 'Audit ' + uuid4().hex[:6]
        owner.post('/business/1/rewards', data={'csrf': token, 'name': name, 'cost': '12'})
        created = last('reward.created', 1)
        assert created['actor_user_id'] == owner_id and created['details'] == {'name': name, 'cost': 12}
        owner.post(f'/business/1/rewards/{created["target_id"]}', data={'csrf': token, 'name': name, 'cost': '20'})
        assert last('reward.updated', 1)['details'] == {'name': name, 'cost': 20, 'old_cost': 12}
        owner.post(f'/business/1/rewards/{created["target_id"]}/toggle', data={'csrf': token})
        assert last('reward.status_changed', 1)['details']['active'] == 0
        # Points : achat puis annulation, avec le motif.
        page = owner.get('/business/1/cashier?cid=1')
        owner.post('/business/1/earn', data={'csrf': csrf(page), 'customer_id': 1, 'amount': '50',
                                             'receipt_ref': 'A-' + uuid4().hex[:8]})
        earned = last('points.earned', 1)
        assert earned['details'] == {'customer_id': 1, 'points': 5, 'amount_centimes': 5000}
        owner.post(f'/business/1/transactions/{earned["target_id"]}/reverse',
                   data={'csrf': token, 'reason': 'Ticket saisi deux fois'})
        reversed_ = last('points.reversed', 1)
        assert reversed_['target_id'] == earned['target_id'] and reversed_['details']['reason'] == 'Ticket saisi deux fois'
        assert re.fullmatch(r'[0-9a-f]{16}', reversed_['request_id'])
        # Export de données personnelles.
        assert owner.get('/business/1/export/clients.csv').status_code == 200
        assert last('export.clients', 1)['actor_user_id'] == owner_id
        owner.post('/logout', data={'csrf': token})
        assert last('auth.logout')['actor_user_id'] == owner_id


def test_audit_entry_and_action_are_saved_together(monkeypatch):
    # Si l'entrée d'audit ne peut pas être écrite, l'action est annulée : rien n'échappe au journal.
    with TestClient(app, raise_server_exceptions=False) as owner:
        signin(owner, 'snack@demo.zidly.local')
        token = csrf(owner.get('/business/1/rewards'))
        name = 'Sans trace ' + uuid4().hex[:6]
        original = zidly.audit

        def broken(c, req, action, **kw):
            if action == 'reward.created':
                raise RuntimeError('journal indisponible')
            return original(c, req, action, **kw)

        monkeypatch.setitem(zidly.__dict__, 'audit', broken)
        assert owner.post('/business/1/rewards', data={'csrf': token, 'name': name, 'cost': '9'}).status_code == 500
    with db() as c:
        assert not c.execute('SELECT 1 FROM rewards WHERE name=?', (name,)).fetchone()


def test_failed_login_is_tied_to_existing_account_only():
    before = count('auth.login_failed')
    with TestClient(app) as visitor:
        token = csrf(visitor.get('/login'))
        visitor.post('/login', data={'csrf': token, 'email': 'inconnu-' + uuid4().hex[:6] + '@exemple.ma', 'password': 'x' * 12})
        assert count('auth.login_failed') == before   # adresse inconnue : rien de conservé
        visitor.post('/login', data={'csrf': token, 'email': 'caisse@demo.zidly.local', 'password': 'mauvais-mot-de-passe'})
    entry = last('auth.login_failed')
    assert entry['target_id'] == user_id('caisse@demo.zidly.local') and entry['actor_user_id'] is None
    with db() as c:
        c.execute('DELETE FROM auth_rate_limits')


def test_no_secret_or_contact_data_in_the_journal():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        token = csrf(owner.get('/business/1/settings'))
        email = 'caissier-' + uuid4().hex[:6] + '@exemple.ma'
        owner.post('/business/1/staff', data={'csrf': token, 'name': 'Caissier Audit', 'email': email,
                                              'password': 'MotDePasseAudit2026'})
        page = owner.get('/business/1/cashier')
        owner.post('/business/1/customers/new', data={'csrf': csrf(page), 'name': 'Client Audit', 'phone': '0611223344'})
    with db() as c:
        dump = ' '.join(str(v) for row in c.execute('SELECT * FROM audit_log') for v in row)
    for secret in (email, 'MotDePasseAudit2026', '0611223344', 'DemoZidly2026', 'ZIDLY-', 'testclient', '127.0.0.1'):
        assert secret not in dump


def test_owner_sees_only_own_business_and_cashier_has_no_access():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        page = owner.get('/business/1/audit')
        assert page.status_code == 200 and 'Journal d’audit' in page.text and 'Connexion' not in page.text
        assert 'Récompense ajoutée' in page.text or 'Points crédités' in page.text
        assert owner.get('/business/2/audit').status_code == 403
        assert owner.get('/admin/audit').status_code == 403
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        assert cashier.get('/business/1/audit').status_code == 403
    with TestClient(app) as admin:
        signin(admin, 'admin@demo.zidly.local')
        everything = admin.get('/admin/audit')
        assert everything.status_code == 200 and 'Connexion' in everything.text
        assert admin.get('/admin/audit?business=2').status_code == 200


def test_journal_cannot_be_edited_or_deleted(tmp_path):
    c = sqlite3.connect(tmp_path / 'audit.sqlite3', isolation_level=None)
    migrations.migrate(c, postgres=False)
    zidly.audit(c, None, 'auth.password_reset', target_id=1)
    for sql in ("UPDATE audit_log SET action='auth.login'", 'DELETE FROM audit_log'):
        with pytest.raises(sqlite3.IntegrityError, match='journal d’audit ne se modifie pas'):
            c.execute(sql)
    with pytest.raises(ValueError):
        zidly.audit(c, None, 'action.inventee')
