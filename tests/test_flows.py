"""Tests end-to-end via TestClient ; python -m pytest -q tests."""
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

if os.getenv("DATABASE_URL"):
    raise RuntimeError("Les tests SQLite ne doivent jamais cibler Neon.")
os.environ["ZIDLY_DB_PATH"] = str(Path(tempfile.gettempdir()) / ("zidly_test_" + uuid4().hex + ".sqlite3"))
from app import app, DB_PATH, seed_demo
seed_demo()


def csrf(page):
    match = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert match, f'Jeton CSRF absent sur {page.url}'
    return match.group(1)


def signin(client, email):
    token = csrf(client.get('/login'))
    res = client.post('/login', data={'csrf': token, 'email': email,
        'password': 'DemoZidly2026!'}, follow_redirects=True)
    assert res.status_code == 200, res.text
    return token


def test_admin_and_tenant_isolation():
    with TestClient(app) as admin:
        assert admin.get('/').status_code == 200
        signin(admin, 'admin@demo.zidly.local')
        page = admin.get('/admin')
        assert 'Snack Atlas' in page.text
        assert 'Café Marina' in page.text
        assert admin.get('/business/1').status_code == 403
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        assert owner.get('/business/1').status_code == 200
        assert owner.get('/business/2').status_code == 403
        assert owner.get('/admin').status_code == 403
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        assert cashier.get('/business/1/cashier').status_code == 200
        assert cashier.get('/business/1/settings').status_code == 403
        assert cashier.get('/business/2/cashier').status_code == 403


def test_points_and_wallet():
    unique_ref = 'TEST-' + uuid4().hex[:12]
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        page=owner.get('/business/1/cashier?q=ZDL-DEMOATLAS001')
        assert 'Amina Cliente' in page.text
        token=csrf(page)
        with sqlite3.connect(DB_PATH) as c:
            before=c.execute('SELECT points FROM customers WHERE card_code=?',('ZDL-DEMOATLAS001',)).fetchone()[0]
            cafe_before=c.execute('SELECT points FROM customers WHERE card_code=?',('ZDL-DEMOMARINA01',)).fetchone()[0]
        res=owner.post('/business/1/earn',data={'csrf':token,'customer_id':1,'amount':'40','receipt_ref':unique_ref},follow_redirects=True)
        assert res.status_code==200, res.text
        with sqlite3.connect(DB_PATH) as c:
            assert c.execute('SELECT points FROM customers WHERE card_code=?',('ZDL-DEMOATLAS001',)).fetchone()[0] == before+4
            assert c.execute('SELECT points FROM customers WHERE card_code=?',('ZDL-DEMOMARINA01',)).fetchone()[0] == cafe_before
        # Le ticket déjà utilisé ne doit jamais redonner des points.
        owner.post('/business/1/earn',data={'csrf':token,'customer_id':1,'amount':'40','receipt_ref':unique_ref})
        with sqlite3.connect(DB_PATH) as c:
            assert c.execute('SELECT points FROM customers WHERE card_code=?',('ZDL-DEMOATLAS001',)).fetchone()[0] == before+4
    with TestClient(app) as consumer:
        signin(consumer,'amina@demo.zidly.local')
        result=consumer.get('/wallet')
        assert result.status_code==200
        assert 'Snack Atlas' in result.text and 'Café Marina' in result.text
        assert consumer.get('/wallet/card/1.png').status_code == 200
        assert consumer.get('/business/1').status_code == 403


def test_new_customer_claim_and_redeem():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        token=csrf(owner.get('/business/1/cashier'))
        name='Client Test '+uuid4().hex[:7]
        res=owner.post('/business/1/customers/new',data={'csrf':token,'name':name,'phone':''},follow_redirects=True)
        assert res.status_code == 200
        match=re.search(r'ZIDLY-[A-Za-z0-9_\-]{20,}',res.text)
        assert match,res.text[:2000]
        claim_code=match.group()
        with sqlite3.connect(DB_PATH) as c:
            cust=c.execute('SELECT id,card_code FROM customers WHERE name=?',(name,)).fetchone()
            cid,card_code=cust
        earn=owner.post('/business/1/earn',data={'csrf':token,'customer_id':cid,'amount':'400','receipt_ref':'T-'+uuid4().hex[:8]},follow_redirects=True)
        assert earn.status_code==200
        with sqlite3.connect(DB_PATH) as c:
            rid=c.execute('SELECT id FROM rewards WHERE business_id=1 AND cost=15').fetchone()[0]
            before=c.execute('SELECT points FROM customers WHERE id=?',(cid,)).fetchone()[0]
        used=owner.post('/business/1/redeem',data={'csrf':token,'customer_id':cid,'reward_id':rid,'key':uuid4().hex},follow_redirects=True)
        assert used.status_code==200
        with sqlite3.connect(DB_PATH) as c:
            after=c.execute('SELECT points FROM customers WHERE id=?',(cid,)).fetchone()[0]
            assert after==before-15
    with TestClient(app) as consumer:
        signin(consumer,'amina@demo.zidly.local')
        token=csrf(consumer.get('/wallet/claim'))
        res=consumer.post('/wallet/claim',data={'csrf':token,'claim_code':claim_code},follow_redirects=True)
        assert res.status_code==200 and card_code in res.text
        # Code à usage unique : une deuxième liaison ne doit pas fonctionner.
        res2=consumer.post('/wallet/claim',data={'csrf':token,'claim_code':claim_code},follow_redirects=True)
        assert 'incorrect' in res2.text


def test_csrf_blocked():
    with TestClient(app) as client:
        assert client.post('/login',data={'email':'admin@demo.zidly.local','password':'DemoZidly2026!'}).status_code == 403


def test_admin_creates_third_tenant():
    uid=uuid4().hex[:8]
    owner_email=f'third-{uid}@example.test'
    with TestClient(app) as admin:
        signin(admin,'admin@demo.zidly.local')
        token=csrf(admin.get('/admin'))
        res=admin.post('/admin/create-business',data={'csrf':token,
            'business_name':'Pizzeria Test '+uid,'owner_name':'Propriétaire Démo',
            'owner_email':owner_email,'password':'TestPassword2026!' },follow_redirects=True)
        assert res.status_code==200
        assert 'Pizzeria Test '+uid in res.text
    with TestClient(app) as new_owner:
        token=csrf(new_owner.get('/login'))
        response=new_owner.post('/login',data={'csrf':token,'email':owner_email,
            'password':'TestPassword2026!'},follow_redirects=True)
        assert response.status_code==200
        assert 'Pizzeria Test '+uid in response.text
        assert new_owner.get('/business/1').status_code==403


def test_qr_signup_creates_card_and_cross_business_reuse():
    email=f'zidly-qr-{uuid4().hex[:12]}@example.test'
    with TestClient(app) as c:
        page=c.get('/join/snack-atlas')
        assert page.status_code==200 and 'Snack Atlas' in page.text
        token=csrf(page)
        register=c.post('/join/snack-atlas',data={'csrf':token,'name':'Client QR Démo','email':email,
            'password':'DemoPassword2026!'},follow_redirects=True)
        assert register.status_code==200,register.text
        assert 'Snack Atlas' in register.text and 'ZDL-' in register.text
        with sqlite3.connect(DB_PATH) as db:
            cid,uid,code=db.execute('''SELECT c.id,c.linked_user_id,c.card_code FROM customers c
                JOIN users u ON u.id=c.linked_user_id WHERE u.email=? AND c.business_id=1''',(email,)).fetchone()
        # Client's QR exists and is a valid PNG.
        picture=c.get(f'/wallet/card/{cid}.png')
        assert picture.status_code==200 and picture.headers['content-type'].startswith('image/png')
        assert picture.content.startswith(b'\x89PNG')
        # Duplicate visits to same business do not create a duplicate membership.
        token=csrf(c.get('/join/snack-atlas'))
        assert c.post('/join/snack-atlas',data={'csrf':token},follow_redirects=True).status_code==200
        # New business: separate card and separate balance.
        token=csrf(c.get('/join/cafe-marina'))
        joined=c.post('/join/cafe-marina',data={'csrf':token},follow_redirects=True)
        assert joined.status_code==200 and 'Café Marina' in joined.text
        with sqlite3.connect(DB_PATH) as db:
            memberships=db.execute('SELECT business_id,card_code,points FROM customers WHERE linked_user_id=?',(uid,)).fetchall()
        assert sorted(x[0] for x in memberships)==[1,2]
        assert memberships[0][1]!=memberships[1][1]
        assert all(x[2]==0 for x in memberships)
        # Real wallet buttons must be disabled until merchant credentials exist.
        assert 'Apple Wallet · bientôt' in joined.text
        assert 'Google Wallet · bientôt' in joined.text
        assert c.get(f'/wallet/apple/{cid}.pkpass').status_code==503
        assert c.get(f'/wallet/google/{cid}').status_code==503
    with TestClient(app) as anonymous:
        assert anonymous.get(f'/wallet/card/{cid}.png').status_code==401
        assert anonymous.get(f'/wallet/apple/{cid}.pkpass').status_code==401
        assert anonymous.get('/business/1/join-qr.png').status_code==401


def test_business_qr_is_unique_and_isolated():
    from PIL import Image
    import io
    with TestClient(app) as owner:
        signin(owner,'snack@demo.zidly.local')
        page=owner.get('/business/1/join-qr')
        assert page.status_code==200
        assert '/join/snack-atlas' in page.text
        img=owner.get('/business/1/join-qr.png')
        assert img.status_code==200 and Image.open(io.BytesIO(img.content)).size[0]>200
        assert owner.get('/business/2/join-qr.png').status_code==403
    with TestClient(app) as cashier:
        signin(cashier,'caisse@demo.zidly.local')
        assert cashier.get('/business/1/join-qr').status_code==403


def test_v04_express_signup_scan_then_confirmed_purchase():
    from urllib.parse import urlparse
    visitor_name='Visiteur '+uuid4().hex[:5]
    with TestClient(app) as visitor:
        join_page=visitor.get('/join/snack-atlas')
        assert join_page.status_code==200
        assert 'Ma carte en quelques secondes' in join_page.text
        token=csrf(join_page)
        response=visitor.post('/join/snack-atlas/express',data={'csrf':token,'name':visitor_name},follow_redirects=True)
        assert response.status_code==200, response.text
        assert 'Votre carte est prête' in response.text and visitor_name in response.text
        assert 'Code de récupération' in response.text
        match=re.search(r'ZIDLY-[A-Za-z0-9_\-]{22,}',response.text)
        assert match, response.text
        recovery=match.group(0)
        with sqlite3.connect(DB_PATH) as db:
            row=db.execute('SELECT id,card_code,points,linked_user_id FROM customers WHERE name=?',(visitor_name,)).fetchone()
        assert row and row[2]==0 and row[3] is None
        cid,qr=row[:2]
        assert qr in response.text
        assert visitor.get(f'/wallet/card/{cid}.png').status_code==200
        second=visitor.get(f'/wallet/card/{cid}')
        assert 'Code de récupération' not in second.text
        assert visitor.get('/join/snack-atlas').status_code==200
        # Same browser has no duplicate card for same snack.
        new_attempt=visitor.post('/join/snack-atlas/express',data={'csrf':token,'name':visitor_name},follow_redirects=True)
        assert new_attempt.status_code==200
        with sqlite3.connect(DB_PATH) as db:
            assert db.execute('SELECT COUNT(*) FROM customers WHERE name=?',(visitor_name,)).fetchone()[0]==1
        with TestClient(app) as cashier:
            signin(cashier,'caisse@demo.zidly.local')
            scanned=cashier.get('/business/1/scan',params={'code':qr},follow_redirects=True)
            assert scanned.status_code==200
            assert 'Carte reconnue' in scanned.text
            assert visitor_name in scanned.text
            assert 'Scanner avec la caméra' in scanned.text
            # Just scanning is not an earn event.
            with sqlite3.connect(DB_PATH) as db:
                assert db.execute('SELECT points FROM customers WHERE id=?',(cid,)).fetchone()[0]==0
            token_cash=csrf(scanned)
            save=cashier.post('/business/1/earn',data={'csrf':token_cash,'customer_id':cid,'amount':'40',
                 'receipt_ref':'EXP-'+uuid4().hex[:8]},follow_redirects=True)
            assert save.status_code==200 and 'Commande validée' in save.text
        # Consumer card shows real database balance after checkout.
        final=visitor.get(f'/wallet/card/{cid}')
        assert '>4</strong>' in final.text
        with TestClient(app) as outsider:
            assert outsider.get(f'/wallet/card/{cid}').status_code==401
            assert outsider.get(f'/wallet/card/{cid}.png').status_code==401
        # A guest can later link this same card to their account.
        register=visitor.get('/register')
        token_reg=csrf(register)
        email=f'v04-{uuid4().hex[:10]}@example.test'
        visitor.post('/register',data={'csrf':token_reg,'name':visitor_name,'email':email,
             'password':'SuperPassword2026!'},follow_redirects=True)
        claimpage=visitor.get('/wallet/claim')
        linked=visitor.post('/wallet/claim',data={'csrf':csrf(claimpage),'claim_code':recovery},follow_redirects=True)
        assert linked.status_code==200 and qr in linked.text


def test_v04_scan_invalid_and_other_restaurant_card():
    with TestClient(app) as owner:
        signin(owner,'snack@demo.zidly.local')
        wrong=owner.get('/business/1/scan',params={'code':'ZDL-DEMOMARINA01'},follow_redirects=True)
        assert wrong.status_code==200 and 'Carte introuvable' in wrong.text
        malformed=owner.get('/business/1/scan',params={'code':'https://not-a-card.com'},follow_redirects=True)
        assert malformed.status_code==200 and 'QR invalide' in malformed.text
    with TestClient(app) as outsider:
        assert outsider.get('/business/1/scan',params={'code':'ZDL-DEMOATLAS001'}).status_code==401
    with TestClient(app) as cafe:
        signin(cafe,'cafe@demo.zidly.local')
        assert cafe.get('/business/1/scan',params={'code':'ZDL-DEMOATLAS001'}).status_code==403


def test_v04_nfc_url_and_home_card_views():
    with TestClient(app) as owner:
        signin(owner,'snack@demo.zidly.local')
        poster=owner.get('/business/1/join-qr')
        assert poster.status_code==200 and 'NFC' in poster.text
        assert '/join/snack-atlas' in poster.text
    with TestClient(app) as buyer:
        signin(buyer,'amina@demo.zidly.local')
        detail=buyer.get('/wallet/card/1')
        assert detail.status_code==200 and 'Présentez ce QR au caissier' in detail.text
        assert '/wallet/card/1.png' in detail.text
        assert buyer.get('/wallet/card/2').status_code==200


def test_wallet_guest_pass_emission_requires_authorized_card(monkeypatch):
    """Un visiteur express peut ajouter sa carte quand les vrais émetteurs sont configurés.
    Un navigateur étranger ne peut ni ouvrir la carte, ni l'installer.
    """
    import app as zidly
    import json
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization

    with TestClient(app) as guest:
        page=guest.get('/join/snack-atlas')
        response=guest.post('/join/snack-atlas/express',data={
            'csrf':csrf(page),'name':'Visiteur Wallet '+uuid4().hex[:6]},follow_redirects=True)
        assert response.status_code==200
        card_id=int(re.search(r'/wallet/card/(\d+)\.png',response.text).group(1))
        # Carte web accessible même sans compte et boutons d'état visibles.
        assert 'Apple Wallet · bientôt' in response.text
        assert 'Google Wallet · bientôt' in response.text
        # Accès accordé à la carte, mais émetteurs absents : réponse 503, et non 401.
        assert guest.get(f'/wallet/apple/{card_id}.pkpass').status_code==503
        assert guest.get(f'/wallet/google/{card_id}').status_code==503
        with TestClient(app) as outsider:
            assert outsider.get(f'/wallet/apple/{card_id}.pkpass').status_code==401
            assert outsider.get(f'/wallet/google/{card_id}').status_code==401
        # Test isolé du flux Apple, sans prétendre signer un vrai certificat Apple.
        monkeypatch.setattr(zidly,'wallet_config',lambda: {'apple':True,'google':False})
        monkeypatch.setattr(zidly,'build_apple_pass',lambda card: b'DEMO_PAS_UN_VRAI_PKPASS')
        apple=guest.get(f'/wallet/apple/{card_id}.pkpass')
        assert apple.status_code==200
        assert apple.headers['content-type'].startswith('application/vnd.apple.pkpass')
        assert apple.content==b'DEMO_PAS_UN_VRAI_PKPASS'
        assert 'Ajouter à Apple Wallet' in guest.get(f'/wallet/card/{card_id}').text
        # Google: vérification de la génération d'un vrai JWT signé, sans contacter Google.
        key=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        pem=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()).decode()
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'service.json'
            path.write_text(json.dumps({'client_email':'zidly-demo@example.iam.gserviceaccount.com',
                'private_key':pem}),encoding='utf8')
            monkeypatch.setenv('ZIDLY_GOOGLE_SERVICE_ACCOUNT_FILE',str(path))
            monkeypatch.setenv('ZIDLY_GOOGLE_ISSUER_ID','123456789')
            monkeypatch.setenv('ZIDLY_PUBLIC_URL','https://zidly.example')
            monkeypatch.setattr(zidly,'wallet_config',lambda: {'apple':False,'google':True})
            google=guest.get(f'/wallet/google/{card_id}',follow_redirects=False)
            assert google.status_code==302
            assert google.headers['location'].startswith('https://pay.google.com/gp/v/save/')
            assert 'Ajouter à Google Wallet' in guest.get(f'/wallet/card/{card_id}').text


def test_v04_cashier_scanner_script_once():
    with TestClient(app) as cashier:
        signin(cashier,'caisse@demo.zidly.local')
        response=cashier.get('/business/1/cashier')
        assert response.status_code==200
        assert '<title>Caisse fidélité | ZIDLY</title>' in response.text
        assert response.text.count('<script src="/static/scanner.js?v=qrfix1" defer></script>')==1
        assert response.text.count('<script src="/static/vendor/html5-qrcode.min.js" defer></script>')==1
        assert cashier.get('/static/scanner.js').status_code==200


def test_private_pages_and_health_have_release_headers():
    with TestClient(app) as client:
        page = client.get('/login')
        assert page.headers['cache-control'] == 'no-store'
        assert page.headers['x-content-type-options'] == 'nosniff'
        assert "frame-ancestors 'none'" in page.headers['content-security-policy']
        assert client.get('/ready').json() == {'status': 'ok'}


def test_login_rate_limit_is_persistent():
    with TestClient(app) as client:
        token = csrf(client.get('/login'))
        data = {'csrf': token, 'email': 'limit-' + uuid4().hex + '@example.test', 'password': 'invalid'}
        for _ in range(8):
            assert client.post('/login', data=data, follow_redirects=False).status_code == 303
        assert client.post('/login', data=data, follow_redirects=False).status_code == 429


def test_regular_form_size_is_bounded():
    with TestClient(app) as client:
        token = csrf(client.get('/login'))
        response = client.post('/login', data={'csrf': token, 'password': 'x' * 70_000})
        assert response.status_code == 413

def test_customer_directory_search_and_pagination():
    key = uuid4().hex[:10]
    with sqlite3.connect(DB_PATH) as db:
        db.executemany(
            'INSERT INTO customers(business_id,name,card_code,created_at) VALUES(?,?,?,?)',
            [(1, f'Page {key} {i:02}', f'ZDL-{key}-{i:02}', '2026-12-04 10:00 UTC') for i in range(51)]
            + [(2, f'Page {key} autre commerce', f'ZDL-{key}-OUT', '2026-12-04 10:00 UTC')],
        )
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        first = owner.get('/business/1/customers', params={'q': key})
        assert first.status_code == 200
        assert f'Page {key} 50' in first.text
        assert f'Page {key} 00' not in first.text
        assert 'autre commerce' not in first.text
        cursor = re.search(r'before=(\d+)', first.text).group(1)
        second = owner.get('/business/1/customers', params={'q': key, 'before': cursor})
        assert f'Page {key} 00' in second.text and f'Page {key} 01' not in second.text
        assert 'Aucun résultat' in owner.get('/business/1/customers', params={'q': '%'}).text
