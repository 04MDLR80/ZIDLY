"""ZIDLY 1.2 : catalogue, scanner QR, vente par produits, historique et carte client."""
import base64
import io
import re
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from fastapi.testclient import TestClient
from PIL import Image

from test_flows import app, DB_PATH, csrf, signin
import app as zidly

HTML = {'Accept': 'text/html,application/xhtml+xml'}


def db():
    return sqlite3.connect(DB_PATH)


def balance(cid):
    with db() as c:
        return c.execute('SELECT points, lifetime_points FROM customers WHERE id=?', (cid,)).fetchone()


def add_product(client, bid, name, price, points, **extra):
    token = csrf(client.get(f'/business/{bid}/products'))
    res = client.post(f'/business/{bid}/dishes', data={'csrf': token, 'name': name, 'price': price,
                                                       'points': points, **extra})
    with db() as c:
        row = c.execute('SELECT id FROM dishes WHERE business_id=? AND name=?', (bid, name)).fetchone()
    return res, (row[0] if row else None)


def review(client, bid, cid, cart, **extra):
    token = csrf(client.get(f'/business/{bid}/sale?cid={cid}'))
    fields = {f'dish_{d}': str(q) for d, q in cart.items()}
    return client.post(f'/business/{bid}/sale/review', data={'csrf': token, 'customer_id': cid, **fields, **extra})


def confirm_fields(page):
    fields = dict(re.findall(r'<input type="hidden" name="(csrf|customer_id|cart|key|sig)" value="([^"]*)"', page.text))
    assert set(fields) == {'csrf', 'customer_id', 'cart', 'key', 'sig'}, page.text[:500]
    return fields


def png_b64(size=(900, 600), color=(200, 40, 40)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, 'PNG')
    return base64.b64encode(buf.getvalue()).decode()


# ---- Image Docker ----

def test_docker_image_ships_every_local_module():
    # Un module importé par app.py mais absent de l'image ferait échouer le démarrage en production.
    root = zidly.ROOT
    source = (root / 'app.py').read_text(encoding='utf-8')
    local = {name for name in re.findall(r'^\s*from (\w+) import', source, re.M) if (root / f'{name}.py').is_file()}
    assert {'final_modules', 'postgres_db', 'sales_module'} <= local
    dockerfile = (root / 'Dockerfile').read_text(encoding='utf-8')
    ignore = (root / '.dockerignore').read_text(encoding='utf-8').split()
    for name in local:
        assert re.search(rf'^COPY .*\b{name}\.py\b', dockerfile, re.M), f'{name}.py absent du Dockerfile'
        assert f'!{name}.py' in ignore, f'{name}.py exclu par .dockerignore'


# ---- Base de données ----

def test_migration_keeps_existing_dishes_and_ledger(tmp_path, monkeypatch):
    # Base créée par la version précédente : plats sans prix ni photo, ledger sans clé.
    old = tmp_path / 'ancienne.sqlite3'
    schema = zidly.SCHEMA.split('CREATE TABLE IF NOT EXISTS ledger_items')[0]
    with sqlite3.connect(old) as c:
        c.executescript(schema)
        c.execute("INSERT INTO users(name,email,password_hash,role,created_at) VALUES('A','a@x','h','merchant','2026-01-01 10:00 UTC')")
        c.execute("INSERT INTO businesses(name,slug,created_at) VALUES('Ancien','ancien','2026-01-01 10:00 UTC')")
        c.execute("INSERT INTO dishes(business_id,name,points) VALUES(1,'Tajine',8)")
        c.execute("INSERT INTO customers(business_id,name,card_code,created_at) VALUES(1,'C','ZDL-OLD00000001','2026-01-01')")
        c.execute("INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,created_at) VALUES(1,1,1,'earn',3,'2026-01-01')")
    monkeypatch.setattr(zidly, 'DB_PATH', old)
    zidly.init_db()
    zidly.init_db()  # relancer le démarrage ne change rien
    with sqlite3.connect(old) as c:
        c.row_factory = sqlite3.Row
        dish = dict(c.execute('SELECT * FROM dishes').fetchone())
        assert dish['name'] == 'Tajine' and dish['points'] == 8
        assert dish['price_centimes'] is None and dish['active'] == 1 and dish['image_jpeg'] is None
        assert c.execute('SELECT idempotency_key FROM ledger').fetchone()[0] is None
        assert c.execute('SELECT COUNT(*) FROM ledger_items').fetchone()[0] == 0
        indexes = {r[1] for r in c.execute("SELECT * FROM sqlite_master WHERE type='index'")}
        assert {'unique_business_idempotency', 'idx_ledger_business_customer'} <= indexes


# ---- Produits ----

def test_products_catalogue_permissions_and_photo():
    name = 'Burger ' + uuid4().hex[:6]
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        page = owner.get('/business/1/products')
        assert page.status_code == 200 and 'Catalogue des produits' in page.text
        res, pid = add_product(owner, 1, name, '35,50', 5, description='Steak et cheddar', image=png_b64())
        assert 'Produit enregistré' in res.text and pid
        with db() as c:
            price, desc, photo, active = c.execute(
                'SELECT price_centimes,description,image_jpeg,active FROM dishes WHERE id=?', (pid,)).fetchone()
        assert price == 3550 and desc == 'Steak et cheddar' and active == 1
        with Image.open(io.BytesIO(photo)) as image:   # ré-encodée et réduite
            assert image.format == 'JPEG' and max(image.size) <= 480
        assert owner.get(f'/business/1/products/{pid}.jpg').headers['content-type'] == 'image/jpeg'
        # Saisies refusées : prix, points, nom en double, image invalide.
        token = csrf(owner.get('/business/1/products'))
        for data, message in [({'name': 'X', 'price': 'abc', 'points': 2}, 'Prix invalide'),
                              ({'name': 'X', 'price': '-1', 'points': 2}, 'Prix invalide'),
                              ({'name': 'X', 'price': '2.555', 'points': 2}, 'Prix invalide'),
                              ({'name': 'X', 'price': '5', 'points': 5000}, 'nombre entier de 0 à 1 000'),
                              ({'name': name, 'price': '5', 'points': 1}, 'déjà ce nom'),
                              ({'name': 'Y' + name, 'price': '5', 'points': 1, 'image': 'pas-une-image'}, 'Image PNG/JPEG/WebP invalide')]:
            refused = owner.post('/business/1/dishes', data={'csrf': token, **data})
            assert message in refused.text, message
        # Modifier puis désactiver ; un produit d'un autre commerce reste introuvable.
        owner.post('/business/1/dishes', data={'csrf': token, 'dish_id': pid, 'name': name, 'price': '36',
                                               'points': 6, 'remove_image': '1'})
        with db() as c:
            assert c.execute('SELECT price_centimes,points,image_jpeg FROM dishes WHERE id=?', (pid,)).fetchone() == (3600, 6, None)
            other = c.execute("INSERT INTO dishes(business_id,name,points,price_centimes) VALUES(2,?,3,1000)",
                              ('Café ' + uuid4().hex[:6],)).lastrowid
        assert owner.post('/business/1/dishes', data={'csrf': token, 'dish_id': other, 'name': 'Pirate',
                                                      'price': '1', 'points': 1}).status_code == 404
        assert owner.post(f'/business/1/dishes/{other}/toggle', data={'csrf': token}).status_code == 404
        owner.post(f'/business/1/dishes/{pid}/toggle', data={'csrf': token})
        with db() as c:
            assert c.execute('SELECT active FROM dishes WHERE id=?', (pid,)).fetchone()[0] == 0
            assert c.execute('SELECT name FROM dishes WHERE id=?', (other,)).fetchone()[0] != 'Pirate'
        assert name not in owner.get('/business/1/sale?cid=1').text  # désactivé : plus proposé
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        assert cashier.get('/business/1/products').status_code == 403
        token = csrf(cashier.get('/business/1/cashier'))
        assert cashier.post('/business/1/dishes', data={'csrf': token, 'name': 'Caisse', 'price': '1',
                                                        'points': 1}).status_code == 403
    with TestClient(app) as stranger:
        signin(stranger, 'cafe@demo.zidly.local')
        assert stranger.get(f'/business/1/products/{pid}.jpg').status_code == 403


# ---- Scanner ----

def test_scanner_identifies_card_of_this_business_only():
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        page = cashier.get('/business/1/scanner')
        assert page.status_code == 200 and 'id="start-qr-camera"' in page.text and 'name="mode" value="sale"' in page.text
        found = cashier.get('/business/1/scan', params={'code': 'zdl-demoatlas001', 'mode': 'sale'})
        assert found.url.path == '/business/1/scanner' and found.url.params['cid'] == '1'
        assert 'Client identifié' in found.text and 'Commencer une transaction' in found.text
        # Carte d'un autre commerce, QR étranger, client d'un autre commerce par identifiant.
        other = cashier.get('/business/1/scan', params={'code': 'ZDL-DEMOMARINA01', 'mode': 'sale'})
        assert other.url.path == '/business/1/scanner' and 'Carte introuvable' in other.text
        assert 'QR invalide' in cashier.get('/business/1/scan', params={'code': 'https://evil', 'mode': 'sale'}).text
        assert cashier.get('/business/1/scanner?cid=2').status_code == 404
        assert cashier.get('/business/2/scanner').status_code == 403
        # Sans mode « sale », le scan garde son comportement d'origine (Mode caisse).
        assert cashier.get('/business/1/scan', params={'code': 'ZDL-DEMOATLAS001'}).url.path == '/business/1/cashier'


# ---- Vente ----

def test_sale_is_computed_by_server_and_credited_once():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        _, burger = add_product(owner, 1, 'Menu ' + uuid4().hex[:6], '45', 7)
        _, drink = add_product(owner, 1, 'Soda ' + uuid4().hex[:6], '12.5', 2)
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        before = balance(1)
        # Champs ajoutés par un navigateur modifié : ignorés, seul le catalogue compte.
        page = review(cashier, 1, 1, {burger: 2, drink: 1}, points='99999', price='0', amount='1',
                      total='0', unit_points='500')
        assert page.status_code == 200 and 'Récapitulatif de la transaction' in page.text
        assert '+16 pts' in page.text and '102.50 DH' in page.text
        assert f'{before[0]} pts' in page.text and f'{before[0] + 16} pts' in page.text
        assert balance(1) == before   # le récapitulatif n'écrit rien
        fields = confirm_fields(page)
        done = cashier.post('/business/1/sale/confirm', data={**fields, 'receipt_ref': ''})
        assert done.url.path.startswith('/business/1/sale/') and '+16 points crédités' in done.text
        lid = int(done.url.path.rsplit('/', 1)[1])
        assert balance(1) == (before[0] + 16, before[1] + 16)
        with db() as c:
            row = c.execute('SELECT kind,points_delta,amount_centimes,receipt_ref,idempotency_key,actor_user_id '
                            'FROM ledger WHERE id=?', (lid,)).fetchone()
            items = c.execute('SELECT dish_id,quantity,unit_price_centimes,unit_points,line_points FROM ledger_items '
                              'WHERE ledger_id=? ORDER BY dish_id', (lid,)).fetchall()
            cashier_id = c.execute("SELECT id FROM users WHERE email='caisse@demo.zidly.local'").fetchone()[0]
        assert row == ('earn', 16, 10250, None, fields['key'], cashier_id)
        assert items == [(burger, 2, 4500, 7, 14), (drink, 1, 1250, 2, 2)]
        # Double clic, retour arrière, réseau qui renvoie : jamais de double crédit.
        again = cashier.post('/business/1/sale/confirm', data=fields)
        assert 'aucun point crédité en double' in again.text and again.url.path == f'/business/1/sale/{lid}'
        assert balance(1) == (before[0] + 16, before[1] + 16)
        # La même clé ne peut pas servir pour un autre client.
        assert cashier.post('/business/1/sale/confirm', data={**fields, 'customer_id': '999'}).status_code == 409
        # Bouton « Précédent » sur le récapitulatif : retour au scanner, rien n'est renvoyé.
        assert cashier.get('/business/1/sale/review').url.path == '/business/1/scanner'
        assert cashier.get('/business/1/sale/confirm').url.path == '/business/1/scanner'
        assert balance(1) == (before[0] + 16, before[1] + 16)


def test_sale_refuses_tampering_and_catalogue_changes():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        name = 'Wrap ' + uuid4().hex[:6]
        _, wrap = add_product(owner, 1, name, '30', 4)
        before = balance(1)
        fields = confirm_fields(review(owner, 1, 1, {wrap: 1}))
        # Panier, points ou signature modifiés : refus, rien n'est crédité.
        for change in ({'cart': f'{wrap}:9'}, {'sig': '0' * 64}, {'key': 'A' * 32}):
            refused = owner.post('/business/1/sale/confirm', data={**fields, **change})
            assert 'Les prix ou les points ont changé' in refused.text
        assert owner.post('/business/1/sale/confirm', data={**fields, 'sig': 'pas-hex'}).status_code == 400
        assert owner.post('/business/1/sale/confirm', data={**fields, 'cart': 'abc'}).status_code == 400
        # Le commerçant modifie les points pendant que le client attend : nouveau récapitulatif exigé.
        token = csrf(owner.get('/business/1/products'))
        owner.post('/business/1/dishes', data={'csrf': token, 'dish_id': wrap, 'name': name, 'price': '30', 'points': 40})
        changed = owner.post('/business/1/sale/confirm', data=fields)
        assert 'Les prix ou les points ont changé' in changed.text and changed.url.path == '/business/1/sale'
        assert changed.url.params['cart'] == f'{wrap}:1'
        # Produit désactivé entre-temps.
        owner.post(f'/business/1/dishes/{wrap}/toggle', data={'csrf': token})
        assert 'plus disponible' in owner.post('/business/1/sale/confirm', data=fields).text
        assert 'plus disponible' in review(owner, 1, 1, {wrap: 1}).text
        # Produit d'un autre commerce, quantités anormales, panier vide.
        with db() as c:
            foreign = c.execute("INSERT INTO dishes(business_id,name,points,price_centimes) VALUES(2,?,50,100)",
                                ('Étranger ' + uuid4().hex[:6],)).lastrowid
        assert 'plus disponible' in review(owner, 1, 1, {foreign: 1}).text
        for bad in ({'dish_abc': '1'}, {f'dish_{foreign}': '-1'}, {f'dish_{foreign}': '1000'}, {f'dish_{foreign}': '1.5'}):
            token = csrf(owner.get('/business/1/sale?cid=1'))
            res = owner.post('/business/1/sale/review', data={'csrf': token, 'customer_id': 1, **bad})
            assert 'Produit ou quantité invalide' in res.text
        assert 'Choisissez au moins un produit' in review(owner, 1, 1, {}).text
        assert balance(1) == before
        # Client d'un autre commerce : introuvable, même avec un produit de ce commerce.
        token = csrf(owner.get('/business/1/products'))
        assert owner.get('/business/1/sale?cid=2').status_code == 404
        assert owner.post('/business/1/sale/review', data={'csrf': token, 'customer_id': 2,
                                                           f'dish_{wrap}': '1'}).status_code == 404


def test_sale_isolation_between_businesses():
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        token = csrf(cashier.get('/business/1/cashier'))
        assert cashier.get('/business/2/sale?cid=2').status_code == 403
        assert cashier.post('/business/2/sale/review', data={'csrf': token, 'customer_id': 2}).status_code == 403
        assert cashier.post('/business/2/sale/confirm', data={'csrf': token, 'customer_id': 2, 'cart': '1:1',
                                                              'key': 'A' * 32, 'sig': '0' * 64}).status_code == 403
    with TestClient(app) as customer:
        signin(customer, 'amina@demo.zidly.local')
        assert customer.get('/business/1/scanner').status_code == 403
        assert customer.get('/business/1/sale?cid=1').status_code == 403
    with TestClient(app) as anonymous:
        assert anonymous.get('/business/1/scanner', headers=HTML, follow_redirects=False).headers['location'].startswith('/login')


def test_sale_is_atomic_when_a_write_fails():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        _, ok = add_product(owner, 1, 'Frites ' + uuid4().hex[:6], '15', 2)
        _, boom = add_product(owner, 1, 'BOOM ' + uuid4().hex[:6], '10', 3)
        fields = confirm_fields(review(owner, 1, 1, {ok: 1, boom: 1}))
        before = balance(1)
        with db() as c:
            count = c.execute('SELECT COUNT(*) FROM ledger').fetchone()[0]
            # Panne simulée au milieu de l'écriture des lignes de produits.
            c.execute(f"CREATE TRIGGER fail_sale BEFORE INSERT ON ledger_items WHEN NEW.dish_id={boom} "
                      "BEGIN SELECT RAISE(ABORT, 'panne simulée'); END")
        try:
            failed = owner.post('/business/1/sale/confirm', data=fields)
        finally:
            with db() as c:
                c.execute('DROP TRIGGER fail_sale')
        assert 'Aucun point ajouté' in failed.text
        assert balance(1) == before
        with db() as c:
            assert c.execute('SELECT COUNT(*) FROM ledger').fetchone()[0] == count
            assert c.execute('SELECT COUNT(*) FROM ledger WHERE idempotency_key=?', (fields['key'],)).fetchone()[0] == 0
        # Une fois la panne réparée, la même vente passe une seule fois.
        owner.post('/business/1/sale/confirm', data=fields)
        assert balance(1)[0] == before[0] + 5


def test_receipt_reference_is_optional_but_unique():
    ref = 'T-' + uuid4().hex[:10]
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        _, tea = add_product(owner, 1, 'Thé ' + uuid4().hex[:6], '10', 1)
        first = owner.post('/business/1/sale/confirm', data={**confirm_fields(review(owner, 1, 1, {tea: 1})), 'receipt_ref': ref})
        assert '+1 points crédités' in first.text
        before = balance(1)
        dup = owner.post('/business/1/sale/confirm', data={**confirm_fields(review(owner, 1, 1, {tea: 2})), 'receipt_ref': ref})
        assert 'déjà été enregistrée' in dup.text and balance(1) == before
        # Le crédit au montant partage la même règle d'unicité.
        token = csrf(owner.get('/business/1/cashier?cid=1'))
        owner.post('/business/1/earn', data={'csrf': token, 'customer_id': 1, 'amount': '40', 'receipt_ref': ref})
        assert balance(1) == before


def test_cashier_dish_form_goes_through_review():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        _, dish = add_product(owner, 1, 'Tacos ' + uuid4().hex[:6], '28', 4)
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        page = cashier.get('/business/1/cashier?cid=1')
        assert f'action="/business/1/sale/review"' in page.text and 'Vente par produits' in page.text
        before = balance(1)
        # Ancien formulaire encore ouvert dans un onglet : renvoyé vers le récapitulatif, sans crédit direct.
        old = cashier.post('/business/1/earn', data={'csrf': csrf(page), 'customer_id': 1, 'credit_mode': 'dishes',
                                                     f'dish_{dish}': '1', 'receipt_ref': 'OLD-' + uuid4().hex[:6]})
        assert old.url.path == '/business/1/sale/review' and 'Récapitulatif de la transaction' in old.text
        assert balance(1) == before


# ---- Historique et annulation ----

def test_history_filters_export_and_reversal_rules():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        product = 'Pizza ' + uuid4().hex[:6]
        _, pizza = add_product(owner, 1, product, '60', 9)
        done = owner.post('/business/1/sale/confirm', data=confirm_fields(review(owner, 1, 1, {pizza: 1})))
        lid = int(done.url.path.rsplit('/', 1)[1])
        page = owner.get('/business/1/transactions', params={'q': 'zdl-demoatlas001'})
        assert f'1 × {product}' in page.text and 'Nadia' in page.text and '60.00 DH' in page.text
        assert product not in owner.get('/business/1/transactions', params={'q': 'personne-inconnue'}).text
        assert product not in owner.get('/business/1/transactions', params={'start': '2999-01-01'}).text
        today = datetime.now(timezone.utc).date().isoformat()   # dates enregistrées en UTC
        assert product in owner.get('/business/1/transactions', params={'start': today, 'end': today}).text
        assert 'Date invalide' in owner.get('/business/1/transactions', params={'start': '31/12/2026'}).text
        csv_text = owner.get('/business/1/export/transactions.csv', params={'q': 'ZDL-DEMOATLAS001'}).text
        assert csv_text.splitlines()[0].endswith('Nom du client;Employé;Produits') and f'1 x {product}' in csv_text
        # Annulation : responsable uniquement, original conservé, motif enregistré.
        token = csrf(owner.get('/business/1/transactions'))
        before = balance(1)
    with TestClient(app) as cashier:
        signin(cashier, 'caisse@demo.zidly.local')
        assert cashier.get('/business/1/transactions').status_code == 403
        assert cashier.post(f'/business/1/transactions/{lid}/reverse',
                            data={'csrf': csrf(cashier.get('/business/1/cashier')), 'reason': 'erreur'}).status_code == 403
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        token = csrf(owner.get('/business/1/transactions'))
        reversed_ = owner.post(f'/business/1/transactions/{lid}/reverse', data={'csrf': token, 'reason': 'Erreur de produit'})
        assert 'Transaction annulée' in reversed_.text and balance(1) == (before[0] - 9, before[1] - 9)
        with db() as c:
            assert c.execute('SELECT points_delta FROM ledger WHERE id=?', (lid,)).fetchone()[0] == 9
            assert c.execute('SELECT COUNT(*) FROM ledger_items WHERE ledger_id=?', (lid,)).fetchone()[0] == 1
            assert c.execute('SELECT reason FROM reversals WHERE ledger_id=?', (lid,)).fetchone()[0] == 'Erreur de produit'
        assert 'Transaction annulée' in owner.get(f'/business/1/sale/{lid}').text
        # Points déjà dépensés : l'annulation est refusée tant que l'échange n'est pas annulé.
        with db() as c:
            spent = c.execute("INSERT INTO customers(business_id,name,card_code,points,lifetime_points,created_at) "
                              "VALUES(1,'Dépensier',?,0,0,'2026-01-01')", ('ZDL-SPENT' + uuid4().hex[:8].upper(),)).lastrowid
        sale = owner.post('/business/1/sale/confirm', data=confirm_fields(review(owner, 1, spent, {pizza: 1})))
        spent_lid = int(sale.url.path.rsplit('/', 1)[1])
        with db() as c:
            c.execute('UPDATE customers SET points=0 WHERE id=?', (spent,))
        refused = owner.post(f'/business/1/transactions/{spent_lid}/reverse', data={'csrf': token, 'reason': 'Erreur'})
        assert 'les points ont déjà été dépensés' in refused.text


# ---- Espace client ----

def test_customer_sees_history_and_live_balance():
    with TestClient(app) as owner:
        signin(owner, 'snack@demo.zidly.local')
        product = 'Glace ' + uuid4().hex[:6]
        _, ice = add_product(owner, 1, product, '20', 3)
    with TestClient(app) as customer:
        signin(customer, 'amina@demo.zidly.local')
        live = customer.get('/wallet/card/1/live').json()
        last = live['last_id']
        with TestClient(app) as again:
            signin(again, 'snack@demo.zidly.local')
            again.post('/business/1/sale/confirm', data=confirm_fields(review(again, 1, 1, {ice: 2})))
        now = customer.get('/wallet/card/1/live').json()
        assert now['last_id'] != last and now['last_kind'] == 'earn' and now['last_points'] == 6
        assert now['points'] == balance(1)[0] and now['business'] == 'Snack Atlas'
        detail = customer.get('/wallet/card/1')
        assert f'2 × {product}' in detail.text and 'id="card-live"' in detail.text and 'card-live.js' in detail.text
        assert f'2 × {product}' in customer.get('/wallet').text
        # Pas d'accès à la carte d'un autre client ni aux noms des employés.
        assert customer.get('/wallet/card/999999/live').status_code == 404
        assert 'Yassine' not in detail.text and 'Nadia' not in detail.text
    with TestClient(app) as stranger:
        signin(stranger, 'snack@demo.zidly.local')
        assert stranger.get('/wallet/card/1/live').status_code == 403
    with TestClient(app) as anonymous:
        assert anonymous.get('/wallet/card/1/live').status_code == 401
