"""Optional integration test against a disposable PostgreSQL database.

Run directly with ZIDLY_TEST_DATABASE_URL set to a test database user that can
create schemas. The script isolates its tables in a new, randomly named schema.
"""
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import os
from pathlib import Path
import re
import sys
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from fastapi.testclient import TestClient
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def csrf(response):
    assert response.status_code == 200, response.text
    return re.search(r'name="csrf" value="([^"]+)"', response.text).group(1)


def main():
    url = os.environ['ZIDLY_TEST_DATABASE_URL']
    schema = 'zidly_test_' + uuid4().hex
    password = uuid4().hex
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
        try:
            os.environ.update(
                DATABASE_URL=make_conninfo(url, options=f'-c search_path={schema}'),
                ZIDLY_ENV='production', ZIDLY_SECRET_KEY=uuid4().hex + uuid4().hex,
                ZIDLY_PUBLIC_URL='https://zidly.example', ZIDLY_HTTPS='1',
            )
            from app import app, connection, hash_password, now

            with TestClient(app, base_url='https://zidly.example') as admin:
                assert admin.get('/ready').status_code == 200
                assert admin.get('/docs').status_code == 404
                assert admin.get('/health', headers={'Host': 'unknown.example'}).status_code == 400
                with connection() as c:
                    c.execute('INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)',
                              ('Administrateur', 'admin@example.com', hash_password(password), 'admin', now()))
                login = admin.post('/login', data={'csrf': csrf(admin.get('/login')),
                                   'email': 'admin@example.com', 'password': password}, follow_redirects=False)
                assert 'secure' in login.headers['set-cookie'].lower()
                for name, email in [('Commerce Alpha', 'alpha@example.com'), ('Commerce Bêta', 'beta@example.com')]:
                    result = admin.post('/admin/create-business', data={'csrf': csrf(admin.get('/admin')),
                                        'business_name': name, 'owner_name': name, 'owner_email': email,
                                        'password': password}, follow_redirects=True)
                    assert result.status_code == 200 and name in result.text, result.text
                with connection() as c:
                    bid = c.execute('SELECT id FROM businesses WHERE name=?', ('Commerce Alpha',)).fetchone()[0]
                    other = c.execute('SELECT id FROM businesses WHERE name=?', ('Commerce Bêta',)).fetchone()[0]
                    slug = c.execute('SELECT slug FROM businesses WHERE id=?', (bid,)).fetchone()[0]
                guest = TestClient(app, base_url='https://zidly.example')
                join_path = f'/join/{slug}'
                card = guest.post(join_path + '/express',
                                  data={'csrf': csrf(guest.get(join_path)), 'name': 'Client test'},
                                  follow_redirects=False)
                cid = int(card.headers['location'].rsplit('/', 1)[1])
                assert guest.get(card.headers['location'] + '.png').status_code == 200

                def owner_client():
                    browser = TestClient(app, base_url='https://zidly.example')
                    browser.post('/login', data={'csrf': csrf(browser.get('/login')),
                                 'email': 'alpha@example.com', 'password': password})
                    return browser

                owner = owner_client()
                second = owner_client()
                assert owner.get(f'/business/{other}').status_code == 403
                assert owner.get(f'/business/{bid}').status_code == 200
                assert 'Client test' in owner.get(f'/business/{bid}/customers?q=client').text
                earn_path = f'/business/{bid}/earn'
                data = {'customer_id': cid, 'amount': '40', 'receipt_ref': 'SAME-TICKET'}

                def earn(browser):
                    token = csrf(browser.get(f'/business/{bid}/cashier'))
                    response = browser.post(earn_path, data={**data, 'csrf': token}, follow_redirects=False)
                    assert response.status_code == 303

                with ThreadPoolExecutor(2) as workers:
                    list(workers.map(earn, (owner, second)))
                with connection() as c:
                    assert c.execute('SELECT points FROM customers WHERE id=?', (cid,)).fetchone()[0] == 4
                    assert c.execute('SELECT COUNT(*) FROM ledger WHERE business_id=?', (bid,)).fetchone()[0] == 1
                assert 'Client test' in owner.get(f'/business/{bid}').text
                subscription = admin.get('/admin/subscriptions')
                assert subscription.status_code == 200
                payment = {'csrf': csrf(subscription), 'amount': '149', 'reference': 'PAY-TEST',
                           'paid_on': '2026-12-04'}
                payment_url = f'/admin/subscriptions/{bid}/payment'
                assert admin.post(payment_url, data=payment, follow_redirects=False).status_code == 303
                # Paiement en double : message d'erreur sur la page, aucune seconde ligne.
                assert admin.post(payment_url, data=payment, follow_redirects=False).status_code == 303
                assert 'PAY-TEST' in admin.get('/admin/subscriptions').text
                with connection() as c:
                    assert c.execute('SELECT COUNT(*) FROM subscription_payments WHERE business_id=?', (bid,)).fetchone()[0] == 1

                # Vente par produits : photo BYTEA, récapitulatif, double confirmation simultanée.
                buffer = io.BytesIO()
                Image.new('RGB', (600, 400), (30, 160, 80)).save(buffer, 'PNG')
                owner.post(f'/business/{bid}/dishes', data={
                    'csrf': csrf(owner.get(f'/business/{bid}/products')), 'name': 'Burger', 'price': '45',
                    'points': '7', 'image': base64.b64encode(buffer.getvalue()).decode()})
                with connection() as c:
                    dish = c.execute('SELECT id FROM dishes WHERE business_id=? AND name=?', (bid, 'Burger')).fetchone()[0]
                photo = owner.get(f'/business/{bid}/products/{dish}.jpg')
                assert photo.status_code == 200 and photo.headers['content-type'] == 'image/jpeg'
                review = owner.post(f'/business/{bid}/sale/review', data={
                    'csrf': csrf(owner.get(f'/business/{bid}/sale?cid={cid}')), 'customer_id': cid, f'dish_{dish}': '2'})
                fields = dict(re.findall(r'<input type="hidden" name="(csrf|customer_id|cart|key|sig)" value="([^"]*)"',
                                         review.text))
                assert len(fields) == 5, review.text

                def confirm(_):
                    return owner.post(f'/business/{bid}/sale/confirm', data=fields, follow_redirects=False).status_code

                with ThreadPoolExecutor(2) as workers:
                    assert list(workers.map(confirm, range(2))) == [303, 303]
                with connection() as c:
                    assert c.execute('SELECT points FROM customers WHERE id=?', (cid,)).fetchone()[0] == 4 + 14
                    assert c.execute('SELECT COUNT(*) FROM ledger WHERE idempotency_key=?', (fields['key'],)).fetchone()[0] == 1
                    assert c.execute('SELECT COUNT(*) FROM ledger_items').fetchone()[0] == 1
                assert guest.get(f'/wallet/card/{cid}/live').json()['points'] == 18
                assert '2 × Burger' in owner.get(f'/business/{bid}/transactions', params={'q': 'client'}).text
                export = owner.get(f'/business/{bid}/export/transactions.csv')
                assert export.status_code == 200 and 'SAME-TICKET' in export.text and '2 x Burger' in export.text
                owner.close()
                second.close()
                guest.close()
            print('PostgreSQL OK : démarrage production, inscription QR, isolation, concurrence, vente par produits et export.')
        finally:
            db.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))


if __name__ == '__main__':
    main()

