"""Vente par produits : scanner QR, récapitulatif, confirmation et suivi côté client.

Le navigateur n'envoie que des quantités. Les prix et les points sont toujours relus
dans le catalogue du commerce, au récapitulatif puis à la confirmation.
"""
import hashlib
import hmac
import re
import secrets

from fastapi import Query, Request, HTTPException
from fastapi.responses import HTMLResponse

MAX_QUANTITY = 999      # même limite que la caisse par plats
MAX_LINES = 200         # produits différents dans une même vente
MAX_POINTS = 100000     # même plafond que le crédit au montant
KEY_FORMAT = re.compile(r'[A-Za-z0-9_-]{20,64}')


def cart_from_fields(fields):
    """Quantités saisies (champs dish_<id>) ; ValueError si une valeur est anormale."""
    cart = {}
    for name, value in fields.items():
        if not name.startswith('dish_'):
            continue
        value = str(value).strip()
        if not value:
            continue
        if not re.fullmatch(r'\d{1,12}', name[5:]) or not re.fullmatch(r'\d{1,3}', value):
            raise ValueError
        if int(value):
            cart[int(name[5:])] = int(value)
    if len(cart) > MAX_LINES:
        raise ValueError
    return cart


def cart_from_text(text):
    """Panier transmis sous la forme « id:quantité,id:quantité »."""
    cart = {}
    for part in str(text or '').split(',')[:MAX_LINES + 1]:
        match = re.fullmatch(r'(\d{1,12}):(\d{1,3})', part)
        if not match or not int(match[2]) or int(match[1]) in cart:
            raise ValueError
        cart[int(match[1])] = int(match[2])
    if len(cart) > MAX_LINES:
        raise ValueError
    return cart


def cart_text(cart):
    return ','.join(f'{dish}:{qty}' for dish, qty in sorted(cart.items()))


def priced_lines(c, bid, cart):
    """Lignes calculées depuis les produits ACTIFS du commerce.
    ValueError si le panier est vide ou cite un produit inconnu, désactivé ou d'un autre commerce."""
    if not cart:
        raise ValueError
    catalogue = {row['id']: row for row in c.execute(
        'SELECT id,name,price_centimes,points FROM dishes WHERE business_id=? AND active=1', (bid,))}
    lines = []
    for dish_id, quantity in sorted(cart.items()):
        product = catalogue.get(dish_id)
        if product is None or not 1 <= quantity <= MAX_QUANTITY:
            raise ValueError
        price = product['price_centimes']
        lines.append({'dish_id': dish_id, 'name': product['name'], 'quantity': quantity,
                      'unit_price_centimes': price, 'unit_points': product['points'],
                      'line_points': quantity * product['points'],
                      'line_centimes': None if price is None else quantity * price})
    points = sum(line['line_points'] for line in lines)
    # Total payé inconnu si un produit n'a pas encore de prix.
    unknown = any(line['line_centimes'] is None for line in lines)
    total = None if unknown else sum(line['line_centimes'] for line in lines)
    return lines, points, total


def install(g):
    app, connection, render, access, flash, redirect, now = (g[k] for k in (
        'app', 'connection', 'render', 'business_access', 'flash', 'redirect', 'now'))
    INTEGRITY_ERRORS, attach_items, authorized_card = g['INTEGRITY_ERRORS'], g['attach_items'], g['authorized_card']
    secret = g['SESSION_SECRET'].encode()

    def signature(bid, cid, cart, points, total, key):
        # Lie la clé d'idempotence au récapitulatif affiché : clé émise par le serveur,
        # même client, mêmes quantités, mêmes points et même total.
        message = f'zidly-sale:{bid}:{cid}:{cart}:{points}:{total}:{key}'.encode()
        return hmac.new(secret, message, hashlib.sha256).hexdigest()

    def customer_of(c, bid, cid):
        row = c.execute('SELECT id,name,card_code,points,lifetime_points FROM customers WHERE id=? AND business_id=?',
                        (cid, bid)).fetchone()
        if not row:
            raise HTTPException(404, 'Client introuvable dans ce commerce.')
        return dict(row)

    def sale_url(bid, cid, cart=None):
        return f'/business/{bid}/sale?cid={cid}' + (f'&cart={cart_text(cart)}' if cart else '')

    def rollback(c):
        try:
            c.execute('ROLLBACK')
        except Exception:  # transaction déjà terminée : rien à annuler
            pass

    @app.get('/business/{bid}/scanner', response_class=HTMLResponse)
    def scanner(req: Request, bid: int, cid: int | None = Query(default=None, gt=0)):
        # Propriétaire et caissiers : identification du client par son QR personnel.
        _, business = access(req, bid)
        client = None
        if cid is not None:
            with connection() as c:
                client = customer_of(c, bid, cid)
        return render(req, 'scanner.html', business=business, client=client, page_title='Scanner QR')

    @app.get('/business/{bid}/sale', response_class=HTMLResponse)
    def sale(req: Request, bid: int, cid: int = Query(gt=0), cart: str = ''):
        _, business = access(req, bid)
        try:
            chosen = cart_from_text(cart) if cart else {}
        except ValueError:
            chosen = {}
        with connection() as c:
            client = customer_of(c, bid, cid)
            products = [dict(r) for r in c.execute('''SELECT id,name,description,price_centimes,points,
                LENGTH(image_jpeg) AS image_size FROM dishes WHERE business_id=? AND active=1 ORDER BY name''', (bid,))]
        return render(req, 'sale.html', business=business, client=client, products=products,
                      chosen=chosen, page_title='Nouvelle vente')

    @app.post('/business/{bid}/sale/review', response_class=HTMLResponse)
    def sale_review(req: Request, bid: int):
        # Récapitulatif calculé par le serveur ; aucune écriture en base.
        _, business = access(req, bid)
        f = req.state.form
        try:
            cid = int(f.get('customer_id', 0))
            if cid < 1:
                raise ValueError
        except ValueError:
            raise HTTPException(400, 'Informations invalides.')
        try:
            cart = cart_from_text(f['cart']) if f.get('cart') else cart_from_fields(f)
        except ValueError:
            flash(req, 'Produit ou quantité invalide. Vérifiez la commande.', 'error')
            return redirect(sale_url(bid, cid))
        with connection() as c:
            client = customer_of(c, bid, cid)
            if not cart:
                flash(req, 'Choisissez au moins un produit.', 'error')
                return redirect(sale_url(bid, cid))
            try:
                lines, points, total = priced_lines(c, bid, cart)
            except ValueError:
                flash(req, 'Un produit n’est plus disponible. Vérifiez la commande.', 'error')
                return redirect(sale_url(bid, cid))
        if not 1 <= points <= MAX_POINTS:
            flash(req, 'La commande doit rapporter entre 1 et 100 000 points.', 'error')
            return redirect(sale_url(bid, cid, cart))
        key = secrets.token_urlsafe(24)
        text = cart_text(cart)
        return render(req, 'sale_review.html', business=business, client=client, lines=lines,
                      points=points, total=total, cart=text, key=key,
                      sig=signature(bid, cid, text, points, total, key),
                      receipt=str(f.get('receipt_ref', '')).strip()[:60], page_title='Récapitulatif')

    def write_sale(c, bid, uid, cid, cart, key, sig, receipt):
        """Dans la transaction ouverte : ('created'|'duplicate', id) ou ('refused', message)."""
        existing = c.execute('SELECT id,customer_id FROM ledger WHERE business_id=? AND idempotency_key=?',
                             (bid, key)).fetchone()
        if existing:
            if existing['customer_id'] != cid:
                raise HTTPException(409, 'Cette transaction a déjà été enregistrée pour un autre client.')
            return 'duplicate', existing['id']
        if not c.execute('SELECT 1 FROM customers WHERE id=? AND business_id=?', (cid, bid)).fetchone():
            raise HTTPException(404, 'Client introuvable dans ce commerce.')
        try:
            lines, points, total = priced_lines(c, bid, cart)
        except ValueError:
            return 'refused', 'Un produit n’est plus disponible. Vérifiez la commande.'
        if not hmac.compare_digest(sig, signature(bid, cid, cart_text(cart), points, total, key)):
            return 'refused', 'Les prix ou les points ont changé. Vérifiez le nouveau récapitulatif.'
        if not 1 <= points <= MAX_POINTS:
            return 'refused', 'La commande doit rapporter entre 1 et 100 000 points.'
        if receipt and c.execute("SELECT 1 FROM ledger WHERE business_id=? AND receipt_ref=? AND kind='earn'",
                                 (bid, receipt)).fetchone():
            return 'refused', 'Cette référence de ticket a déjà été enregistrée. Aucun point ajouté.'
        balances = g['move_points'](c, bid, cid, points, points)
        if not balances:
            raise HTTPException(404, 'Client introuvable dans ce commerce.')
        lid = c.execute('''INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,amount_centimes,
            receipt_ref,idempotency_key,balance_before,balance_after,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                        (bid, cid, uid, 'earn', points, total, receipt, key, *balances, now())).lastrowid
        for line in lines:
            c.execute('''INSERT INTO ledger_items(ledger_id,dish_id,quantity,name,unit_price_centimes,unit_points,line_points)
                VALUES (?,?,?,?,?,?,?)''', (lid, line['dish_id'], line['quantity'], line['name'],
                                            line['unit_price_centimes'], line['unit_points'], line['line_points']))
        return 'created', lid

    @app.post('/business/{bid}/sale/confirm')
    def sale_confirm(req: Request, bid: int):
        user, _ = access(req, bid)
        f = req.state.form
        try:
            cid = int(f.get('customer_id', 0))
            cart = cart_from_text(f.get('cart', ''))
            key, sig = str(f.get('key', '')), str(f.get('sig', ''))
            if cid < 1 or not KEY_FORMAT.fullmatch(key) or not re.fullmatch(r'[0-9a-f]{64}', sig):
                raise ValueError
        except ValueError:
            raise HTTPException(400, 'Informations invalides.')
        receipt = str(f.get('receipt_ref', '')).strip()[:60] or None
        with connection() as c:
            c.execute('BEGIN IMMEDIATE')
            try:
                status, value = write_sale(c, bid, user['id'], cid, cart, key, sig, receipt)
                if status == 'created':
                    sale = c.execute('SELECT points_delta, amount_centimes FROM ledger WHERE id=?', (value,)).fetchone()
                    g['audit'](c, req, 'points.sale', actor=user['id'], business_id=bid, target_id=value,
                               customer_id=cid, points=sale[0], amount_centimes=sale[1])
                c.execute('COMMIT' if status == 'created' else 'ROLLBACK')
            except INTEGRITY_ERRORS:
                # Filet de sécurité : ticket ou clé enregistrés entre-temps. Rien n'est écrit.
                rollback(c)
                status, value = 'refused', 'Cette vente ou ce ticket est déjà enregistré. Aucun point ajouté.'
            except BaseException:
                rollback(c)
                raise
        if status == 'refused':
            flash(req, value, 'error')
            return redirect(sale_url(bid, cid, cart))
        if status == 'duplicate':
            flash(req, 'Cette transaction était déjà enregistrée : aucun point crédité en double.')
        else:
            flash(req, 'Transaction confirmée.')
        return redirect(f'/business/{bid}/sale/{value}')

    @app.get('/business/{bid}/sale/review')
    @app.get('/business/{bid}/sale/confirm')
    def sale_page_reloaded(req: Request, bid: int):
        # Bouton « Précédent » ou page rechargée : rien n'est renvoyé, retour au scanner.
        access(req, bid)
        return redirect(f'/business/{bid}/scanner')

    @app.get('/business/{bid}/sale/{lid:int}', response_class=HTMLResponse)
    def sale_receipt(req: Request, bid: int, lid: int):
        _, business = access(req, bid)
        with connection() as c:
            row = c.execute('''SELECT l.id,l.customer_id,l.points_delta,l.amount_centimes,l.receipt_ref,l.created_at,
                u.name AS actor_name, r.reason FROM ledger l JOIN users u ON u.id=l.actor_user_id
                LEFT JOIN reversals r ON r.ledger_id=l.id
                WHERE l.id=? AND l.business_id=? AND l.kind='earn' ''', (lid, bid)).fetchone()
            if not row:
                raise HTTPException(404, 'Transaction introuvable dans ce commerce.')
            sale_row = dict(row)
            attach_items(c, [sale_row])
            client = customer_of(c, bid, sale_row['customer_id'])
        return render(req, 'sale_receipt.html', business=business, sale=sale_row, client=client,
                      page_title='Transaction confirmée')

    @app.get('/wallet/card/{cid:int}/live')
    def card_live(req: Request, cid: int):
        # Solde à jour pour l'écran du client (compte ZIDLY ou carte express de ce navigateur).
        card = authorized_card(req, cid)
        with connection() as c:
            last = c.execute('''SELECT l.id,l.kind,l.points_delta FROM ledger l WHERE l.customer_id=?
                ORDER BY l.id DESC LIMIT 1''', (cid,)).fetchone()
        return {'points': card['points'], 'business': card['business_name'],
                'last_id': last['id'] if last else 0,
                'last_kind': last['kind'] if last else None,
                'last_points': last['points_delta'] if last else 0}
