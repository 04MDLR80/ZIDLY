"""Modules de gestion ZIDLY, sur les mêmes règles de séparation des commerces."""
import csv, io, re, base64, binascii, logging, time
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode
from fastapi import Request, HTTPException
from fastapi.responses import Response
from PIL import Image, ImageOps, UnidentifiedImageError


class Invalid(ValueError):
    """Erreur de saisie affichée en message sur le formulaire d'origine."""


PASSWORD_CHANGE_LIMIT = 5  # essais du mot de passe actuel par compte et par fenêtre de 10 minutes


def decode_image(raw, box, fmt):
    """Image PNG/JPEG/WebP reçue en base64, réduite pour tenir dans `box`.
    Le fichier est toujours ré-encodé (PNG ou JPEG) : rien n'est servi tel qu'envoyé."""
    try:
        blob = base64.b64decode(raw, validate=True)
        with Image.open(io.BytesIO(blob)) as image:
            if image.format not in ('PNG', 'JPEG', 'WEBP') or image.width * image.height > 4000000:
                raise ValueError
            image = ImageOps.contain(ImageOps.exif_transpose(image).convert('RGBA'), box)
    except (ValueError, OSError, Image.DecompressionBombError, binascii.Error):
        raise Invalid('Image PNG/JPEG/WebP invalide.')
    if fmt == 'JPEG':
        flat = Image.new('RGB', image.size, (255, 255, 255))
        flat.paste(image, mask=image.getchannel('A'))
        image = flat
    buf = io.BytesIO()
    image.save(buf, fmt, **({'quality': 84, 'optimize': True} if fmt == 'JPEG' else {}))
    return buf.getvalue()


def install(g):
    app, connection, render, require, access, flash, redirect, now = (g[k] for k in ('app','connection','render','require','business_access','flash','redirect','now'))
    audit, atomic = g['audit'], g['atomic']
    def refuse(req, message, path):
        flash(req, message, 'error'); return redirect(path)
    def money(value, allow_zero=False):
        try:
            n=Decimal(str(value).replace(',','.'))
            if not n.is_finite() or n<0 or n>1000000 or n.as_tuple().exponent < -2 or (not allow_zero and n==0): raise ValueError
            return int(n*100)
        except (ValueError, InvalidOperation): raise Invalid('Montant invalide.')
    def valid_date(value):
        try: return date.fromisoformat(str(value)).isoformat()
        except ValueError: raise Invalid('Date invalide.')
    def csv_file(filename, headers, rows):
        stream=io.StringIO(); writer=csv.writer(stream,delimiter=';'); writer.writerow(headers)
        def safe(x):
            if x is None: return ''
            if isinstance(x,str) and x.lstrip().startswith(('=','+','-','@')): return "'"+x
            return x
        writer.writerows([[safe(x) for x in row] for row in rows])
        return Response('\ufeff'+stream.getvalue(),media_type='text/csv; charset=utf-8',headers={'Content-Disposition':f'attachment; filename="{filename}"','Cache-Control':'no-store'})

    def ledger_filters(bid, start, end, query):
        # Filtres de l'historique : dates incluses (heure UTC) et client (nom, carte, téléphone).
        sql, params = ['l.business_id=?'], [bid]
        if start:
            sql.append('l.created_at>=?'); params.append(valid_date(start))
        if end:
            sql.append('l.created_at<?'); params.append((date.fromisoformat(valid_date(end))+timedelta(days=1)).isoformat())
        query = query.strip()[:80]
        if query:
            pattern = '%'+query.lower().replace('!','!!').replace('%','!%').replace('_','!_')+'%'
            sql.append("(LOWER(c.name) LIKE ? ESCAPE '!' OR LOWER(c.card_code) LIKE ? ESCAPE '!' OR c.phone LIKE ? ESCAPE '!')")
            params += [pattern, pattern, pattern]
        return ' AND '.join(sql), params

    def ledger_rows(c, bid, start, end, query, limit):
        where, params = ledger_filters(bid, start, end, query)
        rows = [dict(r) for r in c.execute(f'''SELECT l.*,c.name customer_name,c.card_code,u.name actor_name,r.reason
            FROM ledger l JOIN customers c ON c.id=l.customer_id JOIN users u ON u.id=l.actor_user_id
            LEFT JOIN reversals r ON r.ledger_id=l.id WHERE {where} ORDER BY l.id DESC LIMIT {int(limit)}''', tuple(params))]
        return g['attach_items'](c, rows)

    @app.get('/business/{bid}/transactions')
    def transactions(req:Request,bid:int,start:str='',end:str='',q:str=''):
        _,b=access(req,bid,owner=True)
        filters={'start':start[:10],'end':end[:10],'q':q.strip()[:80]}
        try:
            with connection() as c: rows=ledger_rows(c,bid,start,end,q,500)
        except Invalid as err: return refuse(req,str(err),f'/business/{bid}/transactions')
        return render(req,'transactions.html',business=b,rows=rows,filters=filters,
                      export_query=urlencode({k:v for k,v in filters.items() if v}))

    @app.post('/business/{bid}/transactions/{lid}/reverse')
    def reverse(req:Request,bid:int,lid:int):
        u,b=access(req,bid,owner=True); f=req.state.form; reason=str(f.get('reason','')).strip()[:250]
        back=f'/business/{bid}/transactions'
        if len(reason)<3: return refuse(req,'Motif d’annulation obligatoire (3 caractères minimum).',back)
        with connection() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute('SELECT * FROM ledger WHERE id=? AND business_id=?',(lid,bid)).fetchone()
            if not row:
                c.execute('ROLLBACK'); raise HTTPException(404,'Transaction introuvable.')
            if c.execute('SELECT 1 FROM reversals WHERE ledger_id=?',(lid,)).fetchone():
                c.execute('ROLLBACK'); return refuse(req,'Transaction déjà annulée.',back)
            # Opération compensatrice : l'opération d'origine reste intacte dans le registre.
            delta=-row['points_delta']; lifetime=delta if row['kind']=='earn' else 0
            balances=g['move_points'](c,bid,row['customer_id'],delta,lifetime)
            if not balances:
                c.execute('ROLLBACK'); return refuse(req,'Annulation impossible : les points ont déjà été dépensés.',back)
            c.execute('INSERT INTO reversals(ledger_id,actor_user_id,reason,created_at,points_delta,balance_before,balance_after) '
                      'VALUES(?,?,?,?,?,?,?)',(lid,u['id'],reason,now(),delta,*balances))
            audit(c, req, 'points.reversed', actor=u['id'], business_id=bid, target_id=lid,
                  customer_id=row['customer_id'], points=delta, reason=reason)
            c.execute('COMMIT')
        flash(req,'Transaction annulée, historique conservé.'); return redirect(back)

    @app.get('/business/{bid}/export/{kind}.csv')
    def export(req:Request,bid:int,kind:str,start:str='',end:str='',q:str=''):
        u,_=access(req,bid,owner=True)
        with connection() as c:
            if kind=='clients':
                rows=c.execute('SELECT id,name,phone,points,lifetime_points,created_at FROM customers WHERE business_id=? ORDER BY id',(bid,)).fetchall()
                # Export de données personnelles : tracé (loi 09-08).
                audit(c, req, 'export.clients', actor=u['id'], business_id=bid, rows=len(rows))
                return csv_file('clients.csv',['ID','Nom','Téléphone','Points','Cumul','Création'],rows)
            if kind=='transactions':
                # Mêmes filtres que l'écran ; colonnes d'origine conservées, détails ajoutés à la fin.
                try: rows=ledger_rows(c,bid,start,end,q,100000)
                except Invalid as err: return refuse(req,str(err),f'/business/{bid}/transactions')
                audit(c, req, 'export.transactions', actor=u['id'], business_id=bid, rows=len(rows))
                rows.reverse()
                return csv_file('transactions.csv',['ID','Client','Type','Points','Montant (centimes)','Ticket','Date','Motif annulation','Nom du client','Employé','Produits'],
                                [[t['id'],t['customer_id'],t['kind'],t['points_delta'],t['amount_centimes'],t['receipt_ref'],t['created_at'],t['reason'],
                                  t['customer_name'],t['actor_name'],', '.join(f"{i['quantity']} x {i['name']}" for i in t['items'])] for t in rows])
        raise HTTPException(404,'Export inconnu.')

    @app.post('/business/{bid}/staff/{uid}/toggle')
    def staff_toggle(req:Request,bid:int,uid:int):
        u,_=access(req,bid,owner=True)
        with connection() as c, atomic(c):
            cur=c.execute("UPDATE business_members SET enabled=1-enabled WHERE business_id=? AND user_id=? AND role='cashier'",(bid,uid))
            if cur.rowcount!=1: raise HTTPException(404,'Caissier introuvable.')
            enabled=c.execute('SELECT enabled FROM business_members WHERE business_id=? AND user_id=?',(bid,uid)).fetchone()[0]
            audit(c, req, 'staff.access_changed', actor=u['id'], business_id=bid, target_id=uid, enabled=enabled)
        flash(req,'Accès caissier mis à jour.'); return redirect(f'/business/{bid}/settings')

    @app.post('/business/{bid}/branding')
    def branding(req:Request,bid:int):
        u,_=access(req,bid,owner=True); f=req.state.form; color=str(f.get('color',''))
        back=f'/business/{bid}/settings'
        if not re.fullmatch(r'#[0-9a-fA-F]{6}',color): return refuse(req,'Couleur invalide.',back)
        raw=str(f.get('logo','')); logo=None
        if raw:
            if len(raw)>2800000: return refuse(req,'Logo trop volumineux (2 Mo maximum).',back)
            try: logo=decode_image(raw,(256,256),'PNG')
            except Invalid as err: return refuse(req,str(err),back)
        with connection() as c, atomic(c):
            if logo is not None or f.get('remove_logo') == '1':
                c.execute('UPDATE businesses SET brand_color=?, logo_png=? WHERE id=?', (color, logo, bid))
            else:
                c.execute('UPDATE businesses SET brand_color=? WHERE id=?', (color, bid))
            audit(c, req, 'business.branding_changed', actor=u['id'], business_id=bid, target_id=bid, color=color,
                  logo='nouveau' if logo is not None else 'retiré' if f.get('remove_logo') == '1' else None)
        flash(req,'Identité du commerce enregistrée.'); return redirect(f'/business/{bid}/settings')

    @app.get('/brand/{bid}.png')
    def brand(bid:int):
        with connection() as c: row=c.execute('SELECT logo_png FROM businesses WHERE id=? AND active=1',(bid,)).fetchone()
        if not row or not row[0]: raise HTTPException(404,'Logo absent.')
        return Response(row[0],media_type='image/png',headers={'X-Content-Type-Options':'nosniff','Cache-Control':'no-cache'})

    @app.get('/admin/subscriptions')
    def subscriptions(req:Request):
        require(req,'admin')
        with connection() as c:
            rows=c.execute('''SELECT b.id,b.name,b.active,COALESCE(s.status,'trial') status,s.expires_on,COALESCE(s.monthly_centimes,0) monthly_centimes FROM businesses b LEFT JOIN subscriptions s ON s.business_id=b.id ORDER BY b.name''').fetchall()
            payments=c.execute('SELECT p.*,b.name FROM subscription_payments p JOIN businesses b ON b.id=p.business_id ORDER BY p.id DESC LIMIT 100').fetchall()
            total=c.execute('SELECT COALESCE(SUM(amount_centimes),0) FROM subscription_payments WHERE substr(paid_on,1,7)=?',(date.today().isoformat()[:7],)).fetchone()[0]
        return render(req,'subscriptions.html',rows=rows,payments=payments,total=total,today=date.today().isoformat())

    @app.post('/admin/subscriptions/{bid}')
    def subscription_save(req:Request,bid:int):
        admin_user=require(req,'admin'); f=req.state.form; status=str(f.get('status',''))
        if status not in ('trial','active','expired','cancelled'): return refuse(req,'Statut invalide.','/admin/subscriptions')
        try: expiry=valid_date(f['expires_on']) if f.get('expires_on') else None; amount=money(f.get('monthly','0'),True)
        except Invalid as err: return refuse(req,str(err),'/admin/subscriptions')
        with connection() as c, atomic(c):
            if not c.execute('SELECT 1 FROM businesses WHERE id=?',(bid,)).fetchone(): raise HTTPException(404,'Commerce introuvable.')
            c.execute('INSERT INTO subscriptions VALUES(?,?,?,?) ON CONFLICT(business_id) DO UPDATE SET status=excluded.status,expires_on=excluded.expires_on,monthly_centimes=excluded.monthly_centimes',(bid,status,expiry,amount))
            audit(c, req, 'subscription.changed', actor=admin_user['id'], business_id=bid, target_id=bid,
                  status=status, expires_on=expiry, monthly_centimes=amount)
        flash(req,'Abonnement enregistré. La suspension reste manuelle.'); return redirect('/admin/subscriptions')

    @app.post('/admin/subscriptions/{bid}/payment')
    def payment(req:Request,bid:int):
        admin_user=require(req,'admin'); f=req.state.form; ref=str(f.get('reference','')).strip()[:100]; back='/admin/subscriptions'
        try: amount=money(f.get('amount','0')); paid=valid_date(f.get('paid_on',''))
        except Invalid as err: return refuse(req,str(err),back)
        if not ref: return refuse(req,'Référence de paiement obligatoire.',back)
        with connection() as c, atomic(c):
            if not c.execute('SELECT 1 FROM businesses WHERE id=?',(bid,)).fetchone(): raise HTTPException(404,'Commerce introuvable.')
            cur=c.execute('INSERT OR IGNORE INTO subscription_payments(business_id,amount_centimes,reference,paid_on) VALUES(?,?,?,?)',(bid,amount,ref,paid))
            if cur.rowcount!=1: return refuse(req,'Paiement déjà enregistré avec cette référence.',back)
            audit(c, req, 'subscription.payment', actor=admin_user['id'], business_id=bid, target_id=bid,
                  amount_centimes=amount, reference=ref, paid_on=paid)
        flash(req,'Paiement manuel enregistré.'); return redirect('/admin/subscriptions')

    def active_sessions(c, user_id):
        stamp = int(time.time())
        return c.execute('SELECT COUNT(*) FROM user_sessions WHERE user_id=? AND revoked_at IS NULL AND expires_at>? AND last_seen>?',
                         (user_id, stamp, stamp - g['SESSION_IDLE_SECONDS'])).fetchone()[0]

    @app.get('/account/password')
    def password_page(req:Request):
        u=require(req)
        with connection() as c: count=active_sessions(c, u['id'])
        return render(req,'password.html',session_count=count,password_min=g['PASSWORD_MIN'])

    @app.post('/account/sessions/revoke')
    def revoke_other_sessions(req:Request):
        # « Déconnecter mes autres appareils » : téléphone perdu, ordinateur partagé, départ d'un employé.
        u=require(req)
        with connection() as c, atomic(c):
            closed=g['revoke_sessions'](c, u['id'], except_token=req.session.get('sid'))
            audit(c, req, 'auth.sessions_revoked', actor=u['id'], target_id=u['id'], rows=closed)
        flash(req, f'{closed} autre{"s" if closed>1 else ""} session{"s" if closed>1 else ""} fermée{"s" if closed>1 else ""}.' if closed
              else 'Aucune autre session ouverte.')
        return redirect('/account/password')

    @app.post('/account/password')
    def change_password(req:Request):
        u=require(req); f=req.state.form; pw=str(f.get('new_password',''))
        problem=g['password_problem'](pw, str(f.get('confirm','')))
        if problem:
            return refuse(req,problem,'/account/password')
        # Avec une session volée, le mot de passe actuel ne peut pas être deviné sans limite.
        if not g['attempt_allowed'](f'password:{u["id"]}', PASSWORD_CHANGE_LIMIT):
            g['log_event']('auth.rate_limited', logging.WARNING, scope='password', user_id=u['id'])
            return refuse(req,g['TOO_MANY_ATTEMPTS'],'/account/password')
        with connection() as c:
            row = c.execute('SELECT password_hash FROM users WHERE id=? AND session_version=?',
                            (u['id'], u['session_version'])).fetchone()
        if not row or not g['verify_password'](str(f.get('current', '')), row[0]):
            return refuse(req,'Mot de passe actuel incorrect.','/account/password')
        password_hash = g['hash_password'](pw)
        with connection() as c, atomic(c):
            updated = c.execute('UPDATE users SET password_hash=?,session_version=session_version+1 '
                                'WHERE id=? AND session_version=?',
                                (password_hash, u['id'], u['session_version']))
            if updated.rowcount != 1:
                raise HTTPException(409, 'La session a changé. Reconnectez-vous.')
            g['revoke_sessions'](c, u['id'])   # toutes les sessions, y compris celle-ci
            audit(c, req, 'auth.password_changed', actor=u['id'], target_id=u['id'])
        g['log_event']('auth.password_changed', user_id=u['id'])
        req.session.clear(); flash(req,'Mot de passe changé. Reconnectez-vous.'); return redirect('/login')
