"""Corrections et améliorations ZIDLY 1.1 : caisse, connexion, limites, fiche client, Wallet."""
import json
import re
import sqlite3
import tempfile
from pathlib import Path
from uuid import uuid4

import jwt
from fastapi.testclient import TestClient

from test_flows import app, DB_PATH, csrf, signin
import app as zidly

HTML = {'Accept': 'text/html,application/xhtml+xml'}


def h1(page):
    return re.search(r'<h1>(.*?)</h1>', page.text, re.S).group(1).strip()


# ---- Lot 1 : caisse et pages ----

def test_cashier_keeps_selected_customer_after_operations():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        token = csrf(owner.get('/business/1/cashier'))
        # Des clients dont le téléphone contient « 1 » rendaient la recherche « ?q=1 » ambiguë.
        for i in range(3):
            owner.post('/business/1/customers/new', data={'csrf': token, 'name': f'Voisin {uuid4().hex[:5]}',
                                                          'phone': f'061{uuid4().int % 10**7:07d}'})
        earned = owner.post('/business/1/earn', data={'csrf': token, 'customer_id': 1, 'amount': '40',
                                                      'receipt_ref': 'SEL-' + uuid4().hex[:8]})
        assert earned.url.path == '/business/1/cashier' and earned.url.params['cid'] == '1'
        assert 'Commande validée' in earned.text and 'CLIENT SÉLECTIONNÉ' in earned.text
        assert 'Plusieurs résultats' not in earned.text and 'Carte reconnue' not in earned.text
        # Une erreur garde aussi le client à l'écran.
        error = owner.post('/business/1/earn', data={'csrf': token, 'customer_id': 1, 'amount': 'abc',
                                                     'receipt_ref': 'X'})
        assert 'Montant invalide' in error.text and 'CLIENT SÉLECTIONNÉ' in error.text
        with sqlite3.connect(DB_PATH) as c:
            rid = c.execute('SELECT id FROM rewards WHERE business_id=1 AND cost=15').fetchone()[0]
        redeemed = owner.post('/business/1/redeem', data={'csrf': token, 'customer_id': 1, 'reward_id': rid,
                                                            'key': uuid4().hex})
        assert 'CLIENT SÉLECTIONNÉ' in redeemed.text and redeemed.url.params['cid'] == '1'
        # Un client d'un autre commerce n'est jamais affiché par son identifiant.
        other = owner.get('/business/1/cashier', params={'cid': 2})
        assert 'CLIENT SÉLECTIONNÉ' not in other.text and 'DEMOMARINA' not in other.text


def test_new_customer_opens_selected_without_scan_banner():
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        token = csrf(cashier.get('/business/1/cashier'))
        name = 'Nouveau ' + uuid4().hex[:6]
        page = cashier.post('/business/1/customers/new', data={'csrf': token, 'name': name, 'phone': ''})
        assert 'CLIENT SÉLECTIONNÉ' in page.text and name in page.text
        assert 'Carte reconnue' not in page.text
        assert re.search(r'ZIDLY-[A-Za-z0-9_\-]{20,}', page.text)
        # Le caissier n'a pas accès à la fiche client du propriétaire.
        assert 'Voir la fiche' not in page.text


def test_cashier_search_ignores_case_and_wildcards():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        assert 'Amina Cliente' in owner.get('/business/1/cashier', params={'q': 'AMINA'}).text
        assert 'Amina Cliente' in owner.get('/business/1/cashier', params={'q': 'zdl-demoatlas'}).text
        wildcard = owner.get('/business/1/cashier', params={'q': '%'})
        assert 'Amina Cliente' not in wildcard.text and 'Aucun client' in wildcard.text


def test_page_titles_and_privacy_footer(monkeypatch):
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        assert h1(owner.get('/business/1/join-qr')) == 'QR d’inscription'
        transactions = owner.get('/business/1/transactions')
        assert h1(transactions) == 'Transactions'
        assert 'class="side-link selected" href="/business/1/transactions"' in transactions.text
    monkeypatch.setitem(zidly.templates.env.globals, 'privacy_url', 'https://zidly.example/confidentialite')
    with TestClient(app) as visitor:
        home = visitor.get('/')
        assert '· <a href="https://zidly.example/confidentialite">Confidentialité</a>' in home.text
        assert 'Confidentialit?' not in home.text


# ---- Lot 2 : sécurité et messages ----

def test_private_page_redirects_to_login_and_back():
    with TestClient(app) as browser:
        response = browser.get('/business/1/customers', headers=HTML, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers['location'] == '/login?next=/business/1/customers'
        login = browser.get(response.headers['location'])
        assert 'Veuillez vous connecter' in login.text
        assert 'name="next" value="/business/1/customers"' in login.text
        done = browser.post('/login', data={'csrf': csrf(login), 'email': 'snack@demo.zidly.local',
                                            'password': 'DemoZidly2026!', 'next': '/business/1/customers'})
        assert done.url.path == '/business/1/customers' and 'Répertoire clients' in done.text
    with TestClient(app) as robot:
        # Images et appels non HTML : réponse 401 inchangée.
        assert robot.get('/wallet/card/1.png', follow_redirects=False).status_code == 401
        assert robot.get('/business/1/cashier', follow_redirects=False).status_code == 401


def test_login_next_is_never_external_or_for_another_role():
    with TestClient(app) as browser:
        for unsafe in ('//evil.example', 'https://evil.example', '/business/1/earn', '/admin\\@evil'):
            page = browser.get('/login', params={'next': unsafe})
            assert 'name="next" value=""' in page.text
        # Un client ne peut pas être renvoyé vers l'espace commerçant.
        page = browser.get('/login', params={'next': '/business/1'})
        done = browser.post('/login', data={'csrf': csrf(page), 'email': 'amina@demo.zidly.local',
                                            'password': 'DemoZidly2026!', 'next': '/business/1'})
        assert done.url.path == '/wallet'


def test_signups_are_rate_limited(monkeypatch):
    monkeypatch.setattr(zidly, 'SIGNUP_LIMITS', {'express': 2, 'account': 1})
    monkeypatch.setattr(zidly, 'rate_window', lambda: 1_000_000_200)
    with sqlite3.connect(DB_PATH) as db:
        db.execute('DELETE FROM auth_rate_limits')
    try:
        prefix = 'Rafale ' + uuid4().hex[:6]
        for i in range(3):
            with TestClient(app) as visitor:
                page = visitor.get('/join/cafe-marina')
                result = visitor.post('/join/cafe-marina/express', data={'csrf': csrf(page), 'name': f'{prefix} {i}'})
                if i < 2:
                    assert 'Votre carte est prête' in result.text
                else:
                    assert 'Trop d’inscriptions' in result.text
        with sqlite3.connect(DB_PATH) as db:
            assert db.execute('SELECT COUNT(*) FROM customers WHERE name LIKE ?', (prefix + '%',)).fetchone()[0] == 2
        # La limite express est comptée par commerce : un autre commerce reste ouvert.
        with TestClient(app) as visitor:
            page = visitor.get('/join/snack-atlas')
            assert 'Votre carte est prête' in visitor.post('/join/snack-atlas/express',
                                                           data={'csrf': csrf(page), 'name': prefix}).text
        emails = [f'limit-{uuid4().hex[:8]}@example.test' for _ in range(2)]
        for i, email in enumerate(emails):
            with TestClient(app) as visitor:
                page = visitor.get('/register')
                result = visitor.post('/register', data={'csrf': csrf(page), 'name': 'Client Limite',
                                                         'email': email, 'password': 'LimitPassword2026!'})
                assert ('Trop d’inscriptions' in result.text) == (i == 1)
        with sqlite3.connect(DB_PATH) as db:
            assert db.execute('SELECT COUNT(*) FROM users WHERE email IN (?,?)', emails).fetchone()[0] == 1
    finally:
        with sqlite3.connect(DB_PATH) as db:
            db.execute('DELETE FROM auth_rate_limits')


def test_form_errors_are_shown_on_the_form():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        token = csrf(owner.get('/business/1/settings'))
        color = owner.post('/business/1/branding', data={'csrf': token, 'color': 'rouge'})
        assert color.status_code == 200 and color.url.path == '/business/1/settings'
        assert 'Couleur invalide' in color.text
        logo = owner.post('/business/1/branding', data={'csrf': token, 'color': '#123456', 'logo': 'pas-une-image'})
        assert 'Image PNG/JPEG/WebP invalide' in logo.text
        with sqlite3.connect(DB_PATH) as c:
            lid = c.execute("SELECT id FROM ledger WHERE business_id=1 ORDER BY id LIMIT 1").fetchone()[0]
        reason = owner.post(f'/business/1/transactions/{lid}/reverse', data={'csrf': token, 'reason': 'x'})
        assert reason.url.path == '/business/1/transactions' and 'Motif d’annulation obligatoire' in reason.text
        password = owner.post('/account/password', data={'csrf': token, 'current': 'faux', 'new_password': 'court',
                                                         'confirm': 'court'})
        assert password.url.path == '/account/password' and '12 caractères minimum' in password.text
        wrong = owner.post('/account/password', data={'csrf': token, 'current': 'pas-le-bon-mot-de-passe',
                                                      'new_password': 'NouveauSecret2027!', 'confirm': 'NouveauSecret2027!'})
        assert 'Mot de passe actuel incorrect' in wrong.text
        # Le compte reste utilisable : le mot de passe n'a pas changé.
        assert owner.get('/business/1').status_code == 200
    with TestClient(app) as admin:
        signin(admin, 'admin@demo.zidly.local')
        token = csrf(admin.get('/admin/subscriptions'))
        bad = admin.post('/admin/subscriptions/1/payment', data={'csrf': token, 'amount': '-5', 'reference': 'R',
                                                                  'paid_on': '2026-12-01'})
        assert bad.url.path == '/admin/subscriptions' and 'Montant invalide' in bad.text
        date = admin.post('/admin/subscriptions/1', data={'csrf': token, 'status': 'active', 'monthly': '10',
                                                          'expires_on': '31/12/2026'})
        assert 'Date invalide' in date.text


# ---- Lot 3 : fiche client, récompenses, Wallet, liens d'inscription ----

def test_customer_detail_page_is_owner_only_and_isolated():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        sheet = owner.get('/business/1/customers/1')
        assert sheet.status_code == 200 and h1(sheet) == 'Fiche client'
        assert 'Amina Cliente' in sheet.text and 'ZDL-DEMOATLAS001' in sheet.text
        assert 'Opérations de ce client' in sheet.text and 'Achat' in sheet.text
        assert '/business/1/cashier?cid=1' in sheet.text
        assert '/business/1/customers/1"' in owner.get('/business/1/customers', params={'q': 'Amina'}).text
        # Client 2 appartient au Café Marina.
        assert owner.get('/business/1/customers/2').status_code == 404
        assert owner.get('/business/2/customers/2').status_code == 403
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        assert cashier.get('/business/1/customers/1').status_code == 403


def test_owner_can_edit_reward_without_changing_history():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        token = csrf(owner.get('/business/1/rewards'))
        created = owner.post('/business/1/rewards', data={'csrf': token, 'name': 'Thé offert', 'cost': '12'})
        assert created.status_code == 200
        with sqlite3.connect(DB_PATH) as c:
            rid = c.execute("SELECT id FROM rewards WHERE business_id=1 AND name='Thé offert' ORDER BY id DESC").fetchone()[0]
        edited = owner.post(f'/business/1/rewards/{rid}', data={'csrf': token, 'name': 'Thé à la menthe offert', 'cost': '14'})
        assert 'Récompense modifiée' in edited.text and 'Thé à la menthe offert' in edited.text
        with sqlite3.connect(DB_PATH) as c:
            assert c.execute('SELECT name,cost,active FROM rewards WHERE id=?', (rid,)).fetchone() == ('Thé à la menthe offert', 14, 1)
        invalid = owner.post(f'/business/1/rewards/{rid}', data={'csrf': token, 'name': 'Thé', 'cost': '0'})
        assert 'coût de points valide' in invalid.text
        with sqlite3.connect(DB_PATH) as c:
            assert c.execute('SELECT cost FROM rewards WHERE id=?', (rid,)).fetchone()[0] == 14
            other = c.execute('SELECT id FROM rewards WHERE business_id=2').fetchone()[0]
        assert owner.post(f'/business/1/rewards/{other}', data={'csrf': token, 'name': 'Piratage', 'cost': '1'}).status_code == 404
        assert owner.post(f'/business/2/rewards/{other}', data={'csrf': token, 'name': 'Piratage', 'cost': '1'}).status_code == 403
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        token = csrf(cashier.get('/business/1/cashier'))
        assert cashier.post(f'/business/1/rewards/{rid}', data={'csrf': token, 'name': 'Caisse', 'cost': '1'}).status_code == 403


def test_wallet_passes_use_business_colors(monkeypatch):
    monkeypatch.setenv('ZIDLY_APPLE_PASS_TYPE_ID', 'pass.ma.zidly.test')
    monkeypatch.setenv('ZIDLY_APPLE_TEAM_ID', 'TEAM123456')
    card = {'id': 7, 'business_name': 'Café Test', 'points': 12, 'name': 'Sara', 'card_code': 'ZDL-TEST00000001'}
    dark = zidly.apple_pass_content({**card, 'brand_color': '#123456'})
    assert dark['backgroundColor'] == 'rgb(18,52,86)' and dark['foregroundColor'] == 'rgb(255,255,255)'
    light = zidly.apple_pass_content({**card, 'brand_color': '#F5E9A0'})
    assert light['foregroundColor'] == 'rgb(17,23,20)'
    # Couleur absente ou invalide : vert ZIDLY d'origine, à l'identique.
    default = zidly.apple_pass_content({**card, 'brand_color': 'javascript:alert(1)'})
    assert default['backgroundColor'] == 'rgb(22,163,74)' and default['labelColor'] == 'rgb(229,255,235)'

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    with TestClient(app) as owner, TestClient(app) as buyer, tempfile.TemporaryDirectory() as tmp:
        signin(owner, 'snack@demo.zidly.local')
        owner.post('/business/1/branding', data={'csrf': csrf(owner.get('/business/1/settings')), 'color': '#7c2d12'})
        signin(buyer, 'amina@demo.zidly.local')
        path = Path(tmp) / 'service.json'
        path.write_text(json.dumps({'client_email': 'zidly-demo@example.iam.gserviceaccount.com', 'private_key': pem}),
                        encoding='utf8')
        monkeypatch.setenv('ZIDLY_GOOGLE_SERVICE_ACCOUNT_FILE', str(path))
        monkeypatch.setenv('ZIDLY_GOOGLE_ISSUER_ID', '123456789')
        monkeypatch.setenv('ZIDLY_PUBLIC_URL', 'https://zidly.example')
        monkeypatch.setattr(zidly, 'wallet_config', lambda: {'apple': False, 'google': True})
        google = buyer.get('/wallet/google/1', follow_redirects=False)
        token = google.headers['location'].rsplit('/', 1)[1]
        payload = jwt.decode(token, options={'verify_signature': False})
        assert payload['payload']['loyaltyClasses'][0]['hexBackgroundColor'] == '#7C2D12'


def test_new_business_gets_readable_unique_join_link():
    uid = uuid4().hex[:6]
    with TestClient(app) as admin:
        signin(admin, 'admin@demo.zidly.local')
        for name in (f"Crêperie L'Étoile {uid}", 'Café Marina', '***'):
            admin.post('/admin/create-business', data={'csrf': csrf(admin.get('/admin')), 'business_name': name,
                                                       'owner_name': 'Propriétaire', 'password': 'SlugPassword2026!',
                                                       'owner_email': f'slug-{uuid4().hex[:8]}@example.test'})
    with sqlite3.connect(DB_PATH) as c:
        slugs = {row[0] for row in c.execute('SELECT slug FROM businesses')}
    assert f'creperie-l-etoile-{uid}' in slugs
    assert 'cafe-marina' in slugs and 'cafe-marina-2' in slugs  # l'existant n'est jamais modifié
    assert any(s == 'commerce' or s.startswith('commerce-') for s in slugs)
    with TestClient(app) as visitor:
        page = visitor.get(f'/join/creperie-l-etoile-{uid}')
        assert page.status_code == 200 and 'Crêperie L&#39;Étoile' in page.text
