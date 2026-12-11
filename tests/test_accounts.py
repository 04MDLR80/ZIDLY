"""Lot E : Argon2id, règle de mot de passe unique, sessions côté serveur révocables, invitations des caissiers."""
import hashlib
import re
import sqlite3
import time
from uuid import uuid4

from fastapi.testclient import TestClient

from test_flows import app, DB_PATH, csrf, signin
import app as zidly

STRONG = 'PhraseDePasse 2026 sûre'


def db():
    return sqlite3.connect(DB_PATH)


def clone(client):
    """Deuxième navigateur qui reprend le cookie volé / copié d'un premier."""
    other = TestClient(app)
    other.cookies.set('zidly_session', client.cookies.get('zidly_session'))
    return other


def register(client, password):
    email = f'compte-{uuid4().hex[:10]}@exemple.ma'
    token = csrf(client.get('/register'))
    client.post('/register', data={'csrf': token, 'name': 'Compte Test', 'email': email, 'password': password})
    return email


def test_new_passwords_use_argon2id_and_the_single_rule():
    with TestClient(app) as visitor:
        short = register(visitor, 'onze-cars!!')          # 11 caractères : refusé partout
        with db() as c:
            assert not c.execute('SELECT 1 FROM users WHERE email=?', (short,)).fetchone()
        email = register(visitor, STRONG)
        assert visitor.get('/wallet').status_code == 200
    with db() as c:
        stored = c.execute('SELECT password_hash FROM users WHERE email=?', (email,)).fetchone()[0]
    assert stored.startswith('$argon2id$v=19$m=19456,t=2,p=1$')
    assert zidly.password_problem('x' * 11) and zidly.password_problem('x' * 257)
    assert zidly.password_problem('x' * 12, 'y' * 12) == 'Les deux mots de passe saisis sont différents.'
    assert zidly.password_problem('x' * 12) is None


def test_old_pbkdf2_password_still_works_and_is_upgraded():
    salt = bytes(range(16))
    legacy = 'pbkdf2_sha256$350000$' + salt.hex() + '$' + hashlib.pbkdf2_hmac('sha256', b'AncienMotDePasse', salt, 350000).hex()
    email = f'ancien-{uuid4().hex[:8]}@exemple.ma'
    with db() as c:
        c.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES('Ancien',?,?,'customer','2026-01-01')",
                  (email, legacy))
    with TestClient(app) as client:
        token = csrf(client.get('/login'))
        client.post('/login', data={'csrf': token, 'email': email, 'password': 'AncienMotDePasse'})
        assert client.get('/wallet').status_code == 200
    with db() as c:
        assert c.execute('SELECT password_hash FROM users WHERE email=?', (email,)).fetchone()[0].startswith('$argon2id$')
    with TestClient(app) as client:   # nouveau hachage : le même mot de passe fonctionne toujours
        token = csrf(client.get('/login'))
        client.post('/login', data={'csrf': token, 'email': email, 'password': 'AncienMotDePasse'})
        assert client.get('/wallet').status_code == 200


def test_logout_kills_the_session_on_the_server():
    with TestClient(app) as owner:
        token = signin(owner, 'snack@demo.zidly.local')
        copy = clone(owner)
        assert copy.get('/business/1/cashier').status_code == 200
        owner.post('/logout', data={'csrf': csrf(owner.get('/business/1/cashier'))})
        # Le cookie copié avant la déconnexion ne sert plus à rien.
        assert copy.get('/business/1/cashier').status_code == 401
        copy.close()


def test_sign_out_other_devices_keeps_the_current_one():
    with TestClient(app) as phone, TestClient(app) as laptop:
        signin(phone, 'cafe@demo.zidly.local')
        signin(laptop, 'cafe@demo.zidly.local')
        page = laptop.get('/account/password')
        assert 'Déconnecter mes autres appareils' in page.text
        laptop.post('/account/sessions/revoke', data={'csrf': csrf(page)})
        assert laptop.get('/business/2/cashier').status_code == 200
        assert phone.get('/business/2/cashier').status_code == 401
    with db() as c:
        assert c.execute("SELECT COUNT(*) FROM audit_log WHERE action='auth.sessions_revoked'").fetchone()[0] >= 1


def test_password_change_closes_every_session():
    with TestClient(app) as visitor:
        email = register(visitor, STRONG)
        other = clone(visitor)
        page = visitor.get('/account/password')
        visitor.post('/account/password', data={'csrf': csrf(page), 'current': STRONG,
                                                'new_password': STRONG + '!', 'confirm': STRONG + '!'})
        assert visitor.get('/wallet').status_code == 401
        assert other.get('/wallet').status_code == 401
        other.close()
        token = csrf(visitor.get('/login'))
        visitor.post('/login', data={'csrf': token, 'email': email, 'password': STRONG + '!'})
        assert visitor.get('/wallet').status_code == 200


def test_idle_and_expired_sessions_are_refused_and_tokens_are_not_stored():
    with TestClient(app) as client:
        register(client, STRONG)
        assert client.get('/wallet').status_code == 200
        with db() as c:
            sid = c.execute('SELECT MAX(id) FROM user_sessions').fetchone()[0]
            stored = c.execute('SELECT token_hash FROM user_sessions WHERE id=?', (sid,)).fetchone()[0]
            assert re.fullmatch(r'[0-9a-f]{64}', stored)
            c.execute('UPDATE user_sessions SET last_seen=? WHERE id=?', (int(time.time()) - 8 * 86400, sid))
        assert client.get('/wallet').status_code == 401
    with TestClient(app) as client:
        register(client, STRONG)
        with db() as c:
            c.execute('UPDATE user_sessions SET expires_at=? WHERE id=(SELECT MAX(id) FROM user_sessions)', (int(time.time()) - 1,))
        assert client.get('/wallet').status_code == 401


def test_cashier_invitation_flow():
    email = f'caissier-{uuid4().hex[:8]}@exemple.ma'
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        page = owner.get('/business/1/settings')
        assert 'name="password"' not in page.text.split('Ajouter un caissier')[1]
        shown = owner.post('/business/1/staff', data={'csrf': csrf(page), 'name': 'Yassine', 'email': email})
        link = re.search(r'value="(http[^"]+/invitation/([A-Za-z0-9_-]{43}))"', shown.text)
        assert link and 'Invitation en attente' in shown.text
        assert link.group(1) not in owner.get('/business/1/settings').text   # affiché une seule fois
        token = link.group(2)
    with db() as c:
        uid = c.execute('SELECT id FROM users WHERE email=?', (email,)).fetchone()[0]
        assert c.execute('SELECT password_hash FROM users WHERE id=?', (uid,)).fetchone()[0] == '!invitation'
        assert not c.execute('SELECT 1 FROM invitations WHERE token_hash=?', (token,)).fetchone()   # empreinte seulement
    with TestClient(app) as cashier:
        # Avant l'invitation : aucune connexion possible, même avec le marqueur comme mot de passe.
        login = csrf(cashier.get('/login'))
        cashier.post('/login', data={'csrf': login, 'email': email, 'password': '!invitation'})
        assert cashier.get('/business/1/scanner').status_code == 401
        form = cashier.get(f'/invitation/{token}')
        assert 'Bienvenue, Yassine' in form.text and 'Snack Atlas' in form.text
        cashier.post(f'/invitation/{token}', data={'csrf': csrf(form), 'password': 'court', 'confirm': 'court'})
        assert cashier.get('/business/1/scanner').status_code == 401
        done = cashier.post(f'/invitation/{token}', data={'csrf': csrf(form), 'password': STRONG, 'confirm': STRONG},
                            follow_redirects=False)
        assert done.headers['location'] == '/business/1/scanner'
        assert cashier.get('/business/1/scanner').status_code == 200
        assert cashier.get('/business/1/settings').status_code == 403          # reste caissier
        assert 'Invitation indisponible' in cashier.get(f'/invitation/{token}').text  # usage unique
    with db() as c:
        assert c.execute("SELECT 1 FROM audit_log WHERE action='staff.invitation_accepted' AND actor_user_id=?", (uid,)).fetchone()


def test_new_link_replaces_the_old_one_and_is_owner_only():
    email = f'oubli-{uuid4().hex[:8]}@exemple.ma'
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        page = owner.get('/business/1/settings')
        first = re.search(r'/invitation/([A-Za-z0-9_-]{43})"',
                          owner.post('/business/1/staff', data={'csrf': csrf(page), 'name': 'Oubli', 'email': email}).text).group(1)
        with db() as c:
            uid = c.execute('SELECT id FROM users WHERE email=?', (email,)).fetchone()[0]
        second = re.search(r'/invitation/([A-Za-z0-9_-]{43})"',
                           owner.post(f'/business/1/staff/{uid}/invite', data={'csrf': csrf(page)}).text).group(1)
        assert first != second
        assert 'Invitation indisponible' in owner.get(f'/invitation/{first}').text
        assert 'Bienvenue' in owner.get(f'/invitation/{second}').text
        assert owner.post('/business/1/staff/1/invite', data={'csrf': csrf(page)}).status_code == 404  # le propriétaire n'est pas un caissier
    with TestClient(app) as other_owner:
        signin(other_owner, 'cafe@demo.zidly.local')
        token = csrf(other_owner.get('/business/2/settings'))
        assert other_owner.post(f'/business/1/staff/{uid}/invite', data={'csrf': token}).status_code == 403
        assert other_owner.post(f'/business/2/staff/{uid}/invite', data={'csrf': token}).status_code == 404
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        token = csrf(cashier.get('/business/1/cashier'))
        assert cashier.post(f'/business/1/staff/{uid}/invite', data={'csrf': token}).status_code == 403
