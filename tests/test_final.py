import base64, io, sqlite3
from uuid import uuid4
from fastapi.testclient import TestClient
from PIL import Image
from test_flows import app, DB_PATH, csrf, signin


def test_reversal_and_export():
    with TestClient(app) as owner:
        signin(owner,'snack@demo.zidly.local'); token=csrf(owner.get('/business/1/transactions'))
        ref='FINAL-'+uuid4().hex
        with sqlite3.connect(DB_PATH) as c: before=c.execute('SELECT points FROM customers WHERE id=1').fetchone()[0]
        assert owner.post('/business/1/earn',data={'csrf':token,'customer_id':1,'amount':'50','receipt_ref':ref}).status_code==200
        with sqlite3.connect(DB_PATH) as c: lid=c.execute('SELECT id FROM ledger WHERE receipt_ref=?',(ref,)).fetchone()[0]
        assert owner.post(f'/business/1/transactions/{lid}/reverse',data={'csrf':token,'reason':'Ticket incorrect'}).status_code==200
        # Double annulation refusée, avec un message sur la page des transactions.
        again=owner.post(f'/business/1/transactions/{lid}/reverse',data={'csrf':token,'reason':'Bis'})
        assert again.status_code==200 and 'Transaction déjà annulée' in again.text
        with sqlite3.connect(DB_PATH) as c: assert c.execute('SELECT points FROM customers WHERE id=1').fetchone()[0]==before
        assert 'Ticket incorrect' in owner.get('/business/1/export/transactions.csv').text
        assert owner.get('/business/2/export/clients.csv').status_code==403
        assert owner.get('/business/1/export/clients.csv').status_code==200
        assert owner.get('/business/1').status_code==200


def test_subscription_and_payment():
    with TestClient(app) as admin:
        signin(admin,'admin@demo.zidly.local'); token=csrf(admin.get('/admin/subscriptions'))
        assert admin.post('/admin/subscriptions/1',data={'csrf':token,'status':'active','monthly':'149','expires_on':'2028-01-01'}).status_code==200
        data={'csrf':token,'amount':'149','reference':uuid4().hex,'paid_on':'2026-12-03'}
        assert admin.post('/admin/subscriptions/1/payment',data=data).status_code==200
        duplicate=admin.post('/admin/subscriptions/1/payment',data=data)
        assert duplicate.status_code==200 and 'Paiement déjà enregistré' in duplicate.text
        with sqlite3.connect(DB_PATH) as c:
            assert c.execute('SELECT COUNT(*) FROM subscription_payments WHERE reference=?',(data['reference'],)).fetchone()[0]==1
        assert data['reference'] in admin.get('/admin/subscriptions').text
    with TestClient(app) as owner:
        signin(owner,'snack@demo.zidly.local'); assert owner.get('/admin/subscriptions').status_code==403


def test_branding_and_cashier_disable():
    with TestClient(app) as owner, TestClient(app) as cashier:
        signin(owner,'snack@demo.zidly.local'); signin(cashier,'caisse@demo.zidly.local'); token=csrf(owner.get('/business/1/settings'))
        bio=io.BytesIO();Image.new('RGB',(32,32),'blue').save(bio,'PNG')
        assert owner.post('/business/1/branding',data={'csrf':token,'color':'#123456','logo':base64.b64encode(bio.getvalue()).decode()}).status_code==200
        assert owner.get('/brand/1.png').headers['content-type']=='image/png'
        assert '#123456' in owner.get('/business/1/join-qr').text
        with sqlite3.connect(DB_PATH) as c: uid=c.execute("SELECT id FROM users WHERE email='caisse@demo.zidly.local'").fetchone()[0]
        try:
            assert owner.post(f'/business/1/staff/{uid}/toggle',data={'csrf':token}).status_code==200
            assert cashier.get('/business/1/cashier').status_code==403
        finally: owner.post(f'/business/1/staff/{uid}/toggle',data={'csrf':token})
        assert cashier.get('/business/1/cashier').status_code==200
        assert cashier.get('/business/1/export/clients.csv').status_code==403
