"""Lot A : limites d'essais fiables, échange de récompense sans doublon, erreurs et journal."""
import json
import logging
import re
import sqlite3
import threading
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from test_flows import app, DB_PATH, csrf, signin
import app as zidly


@pytest.fixture
def clean_limits():
    with sqlite3.connect(DB_PATH) as c:
        c.execute('DELETE FROM auth_rate_limits')
    yield
    with sqlite3.connect(DB_PATH) as c:
        c.execute('DELETE FROM auth_rate_limits')


def failed_login(client, email, forwarded):
    token = csrf(client.get('/login'))
    return client.post('/login', data={'csrf': token, 'email': email, 'password': 'mauvais-mot-de-passe'},
                       headers={'X-Forwarded-For': forwarded}, follow_redirects=False)


# ---- Adresse du visiteur ----

def test_client_ip_uses_the_address_added_by_the_trusted_proxy(monkeypatch):
    class Req:
        def __init__(self, header):
            self.headers = __import__('starlette.datastructures', fromlist=['Headers']).Headers(
                {'x-forwarded-for': header} if header is not None else {})
            self.client = type('C', (), {'host': '10.0.0.1'})()
    monkeypatch.setattr(zidly, 'PROXY_HOPS', 1)
    assert zidly.client_ip(Req('6.6.6.6, 203.0.113.9')) == '203.0.113.9'   # 6.6.6.6 écrit par le visiteur
    assert zidly.client_ip(Req('203.0.113.9')) == '203.0.113.9'
    assert zidly.client_ip(Req('pas-une-adresse')) == '10.0.0.1'
    assert zidly.client_ip(Req(None)) == '10.0.0.1'
    monkeypatch.setattr(zidly, 'PROXY_HOPS', 2)
    assert zidly.client_ip(Req('6.6.6.6, 198.51.100.7, 10.1.1.1')) == '198.51.100.7'
    monkeypatch.setattr(zidly, 'PROXY_HOPS', 0)
    assert zidly.client_ip(Req('6.6.6.6')) == '10.0.0.1'   # sans proxy déclaré, l'en-tête est ignoré


def test_spoofed_forwarded_header_does_not_reset_the_limits(monkeypatch, clean_limits):
    monkeypatch.setattr(zidly, 'PROXY_HOPS', 1)
    email = 'cible-' + uuid4().hex[:8] + '@example.test'
    with TestClient(app) as client:
        # Même visiteur réel (203.0.113.5), adresse inventée différente à chaque essai.
        codes = [failed_login(client, email, f'10.9.{i}.1, 203.0.113.5').status_code for i in range(9)]
    assert codes[:8] == [303] * 8 and codes[8] == 429


def test_account_limit_holds_across_many_addresses(monkeypatch, clean_limits):
    monkeypatch.setattr(zidly, 'PROXY_HOPS', 1)
    email = 'cible-' + uuid4().hex[:8] + '@example.test'
    limit = zidly.LOGIN_LIMITS['account']
    with TestClient(app) as client:
        codes = [failed_login(client, email, f'198.51.100.{i}').status_code for i in range(limit + 1)]
        assert codes[:limit] == [303] * limit and codes[limit] == 429
        assert 'Retry-After' in failed_login(client, email, '198.51.100.250').headers
        # Un autre compte n'est pas bloqué.
        assert failed_login(client, 'autre-' + email, '198.51.100.251').status_code == 303


def test_successful_login_resets_the_account_counter(clean_limits):
    with TestClient(app) as client:
        for _ in range(5):
            failed_login(client, 'snack@demo.zidly.local', '1.1.1.1')
        signin(client, 'snack@demo.zidly.local')
    with sqlite3.connect(DB_PATH) as c:
        buckets = {zidly.login_bucket('account:snack@demo.zidly.local'),
                   zidly.login_bucket('login:testclient:snack@demo.zidly.local')}
        assert not c.execute(f'SELECT COUNT(*) FROM auth_rate_limits WHERE bucket IN (?,?)', tuple(buckets)).fetchone()[0]


def test_password_change_attempts_are_limited(clean_limits):
    email = 'mdp-' + uuid4().hex[:8] + '@example.test'
    with sqlite3.connect(DB_PATH) as c:
        c.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES('Test',?,?,'customer','2026-01-01')",
                  (email, zidly.hash_password('DemoZidly2026!')))
    with TestClient(app) as client:
        signin(client, email)
        token = csrf(client.get('/account/password'))
        attempt = lambda current: client.post('/account/password', data={
            'csrf': token, 'current': current, 'new_password': 'NouveauMotDePasse!42', 'confirm': 'NouveauMotDePasse!42'})
        for _ in range(5):
            assert 'Mot de passe actuel incorrect' in attempt('faux-mot-de-passe').text
        # Même le bon mot de passe est refusé tant que la fenêtre n'est pas écoulée.
        assert 'Trop de tentatives' in attempt('DemoZidly2026!').text
    with sqlite3.connect(DB_PATH) as c:
        stored = c.execute('SELECT password_hash FROM users WHERE email=?', (email,)).fetchone()[0]
    assert zidly.verify_password('DemoZidly2026!', stored)


# ---- Échange de récompense ----

def redeem_setup(owner):
    page = owner.get('/business/1/cashier?cid=1')
    key = re.search(r'name="key" value="([^"]+)"', page.text).group(1)
    with sqlite3.connect(DB_PATH) as c:
        c.execute('UPDATE customers SET points=points+100 WHERE id=1')
        rid = c.execute('SELECT id FROM rewards WHERE business_id=1 AND cost=15').fetchone()[0]
    return csrf(page), key, rid


def points(cid=1):
    with sqlite3.connect(DB_PATH) as c:
        return c.execute('SELECT points FROM customers WHERE id=?', (cid,)).fetchone()[0]


def test_redeem_double_click_debits_once():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        token, key, rid = redeem_setup(owner)
        before = points()
        data = {'csrf': token, 'customer_id': 1, 'reward_id': rid, 'key': key}
        first = owner.post('/business/1/redeem', data=data, follow_redirects=True)
        second = owner.post('/business/1/redeem', data=data, follow_redirects=True)
        assert 'utilisée' in first.text and 'aucun point débité en double' in second.text
        assert points() == before - 15
        # La clé ne peut pas servir pour un autre client.
        assert owner.post('/business/1/redeem', data={**data, 'customer_id': 3}).status_code == 409
        # Sans clé (ancienne page restée ouverte), rien n'est débité.
        missing = owner.post('/business/1/redeem', data={k: v for k, v in data.items() if k != 'key'}, follow_redirects=True)
        assert 'Formulaire expiré' in missing.text and points() == before - 15
        # Chaque affichage de la caisse donne une nouvelle clé.
        assert owner.get('/business/1/cashier?cid=1').text.count(key) == 0


def test_simultaneous_redeems_with_same_key_debit_once():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        token, key, rid = redeem_setup(owner)
        before = points()
        data = {'csrf': token, 'customer_id': 1, 'reward_id': rid, 'key': key}
        results = []
        threads = [threading.Thread(target=lambda: results.append(owner.post('/business/1/redeem', data=data, follow_redirects=False).status_code))
                   for _ in range(4)]
        for t in threads: t.start()
        for t in threads: t.join()
    assert results == [303] * 4
    assert points() == before - 15
    with sqlite3.connect(DB_PATH) as c:
        assert c.execute('SELECT COUNT(*) FROM ledger WHERE idempotency_key=?', (key,)).fetchone()[0] == 1


def test_reward_rename_keeps_the_name_in_history():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        token, key, rid = redeem_setup(owner)
        with sqlite3.connect(DB_PATH) as c:
            old_name = c.execute('SELECT name FROM rewards WHERE id=?', (rid,)).fetchone()[0]
        owner.post('/business/1/redeem', data={'csrf': token, 'customer_id': 1, 'reward_id': rid, 'key': key})
        new_name = 'Renommée ' + uuid4().hex[:6]
        owner.post(f'/business/1/rewards/{rid}', data={'csrf': token, 'name': new_name, 'cost': 15})
        page = owner.get('/business/1/customers/1').text
        try:
            assert old_name in page and new_name not in page
        finally:
            owner.post(f'/business/1/rewards/{rid}', data={'csrf': token, 'name': old_name, 'cost': 15})
    with sqlite3.connect(DB_PATH) as c:
        assert c.execute('SELECT reward_name FROM ledger WHERE idempotency_key=?', (key,)).fetchone()[0] == old_name


# ---- Erreurs et journal ----

def test_unexpected_error_shows_a_clean_page_with_reference(caplog):
    def boom():
        raise RuntimeError('détail interne secret')
    app.add_api_route('/__test-erreur', boom)
    try:
        with caplog.at_level(logging.INFO, logger='zidly'), TestClient(app, raise_server_exceptions=False) as client:
            res = client.get('/__test-erreur', headers={'Accept': 'text/html'})
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, 'path', '') != '/__test-erreur']
    assert res.status_code == 500
    assert 'Erreur inattendue' in res.text and 'détail interne' not in res.text and 'Traceback' not in res.text
    reference = res.headers['X-Request-ID']
    assert reference in res.text
    assert res.headers['Content-Security-Policy'] and res.headers['X-Content-Type-Options'] == 'nosniff'
    errors = [r for r in caplog.records if r.getMessage() == 'request.error']
    assert errors and errors[0].fields['request_id'] == reference and errors[0].exc_info


def test_request_log_is_json_without_query_or_personal_data(caplog):
    with caplog.at_level(logging.INFO, logger='zidly'), TestClient(app) as client:
        signin(client, 'snack@demo.zidly.local')
        res = client.get('/business/1/cashier', params={'q': '0600000001'})
    assert re.fullmatch(r'[0-9a-f]{16}', res.headers['X-Request-ID'])
    formatter = zidly.JsonLogFormatter()
    lines = [json.loads(formatter.format(r)) for r in caplog.records if r.name == 'zidly']
    request = [l for l in lines if l['event'] == 'request' and l['path'] == '/business/1/cashier']
    assert request and request[-1]['status'] == 200 and request[-1]['request_id'] == res.headers['X-Request-ID']
    text = '\n'.join(json.dumps(l, ensure_ascii=False) for l in lines)
    assert '0600000001' not in text and 'snack@demo' not in text and 'DemoZidly2026' not in text
    assert any(l['event'] == 'auth.login' and 'forwarded_hops' in l for l in lines)


# ---- Accessibilité ----

def test_accessibility_fixes():
    css = (zidly.ROOT / 'static' / 'app.css').read_text(encoding='utf-8')
    assert re.search(r'prefers-reduced-motion:reduce\)\{[^}]*animation:none!important', css)
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        page = owner.get('/business/1/transactions').text
        cashier = owner.get('/business/1/cashier?cid=1').text
    assert 'aria-label="Motif de l’annulation' in page and 'data-confirm=' in page
    assert cashier.count('data-once') >= 3
