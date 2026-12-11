"""Modules de gestion ZIDLY, sur les mêmes règles de séparation des commerces."""
import csv, io, re, base64, binascii
from datetime import date
from decimal import Decimal, InvalidOperation
from fastapi import Request, HTTPException
from fastapi.responses import Response
from PIL import Image, ImageOps, UnidentifiedImageError


class Invalid(ValueError):
    """Erreur de saisie affichée en message sur le formulaire d'origine."""


def install(g):
    app, connection, render, require, access, flash, redirect, now = (g[k] for k in ('app','connection','render','require','business_access','flash','redirect','now'))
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

    @app.get('/business/{bid}/transactions')
    def transactions(req:Request,bid:int):
        _,b=access(req,bid,owner=True)
        with connection() as c:
            rows=c.execute('''SELECT l.*,c.name customer_name,u.name actor_name,r.reason FROM ledger l JOIN customers c ON c.id=l.customer_id JOIN users u ON u.id=l.actor_user_id LEFT JOIN reversals r ON r.ledger_id=l.id WHERE l.business_id=? ORDER BY l.id DESC LIMIT 500''',(bid,)).fetchall()
        return render(req,'transactions.html',business=b,rows=rows)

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
            delta=row['points_delta']; lifetime=delta if row['kind']=='earn' else 0
            result=c.execute('UPDATE customers SET points=points-?,lifetime_points=lifetime_points-? WHERE id=? AND business_id=? AND points-?>=0 AND lifetime_points-?>=0',(delta,lifetime,row['customer_id'],bid,delta,lifetime))
            if result.rowcount!=1:
                c.execute('ROLLBACK'); return refuse(req,'Annulation impossible : les points ont déjà été dépensés.',back)
            c.execute('INSERT INTO reversals VALUES(?,?,?,?)',(lid,u['id'],reason,now())); c.execute('COMMIT')
        flash(req,'Transaction annulée, historique conservé.'); return redirect(back)

    @app.get('/business/{bid}/export/{kind}.csv')
    def export(req:Request,bid:int,kind:str):
        access(req,bid,owner=True)
        with connection() as c:
            if kind=='clients':
                rows=c.execute('SELECT id,name,phone,points,lifetime_points,created_at FROM customers WHERE business_id=? ORDER BY id',(bid,)).fetchall()
                return csv_file('clients.csv',['ID','Nom','Téléphone','Points','Cumul','Création'],rows)
            if kind=='transactions':
                rows=c.execute('SELECT l.id,l.customer_id,l.kind,l.points_delta,l.amount_centimes,l.receipt_ref,l.created_at,r.reason FROM ledger l LEFT JOIN reversals r ON r.ledger_id=l.id WHERE l.business_id=? ORDER BY l.id',(bid,)).fetchall()
                return csv_file('transactions.csv',['ID','Client','Type','Points','Montant (centimes)','Ticket','Date','Motif annulation'],rows)
        raise HTTPException(404,'Export inconnu.')

    @app.post('/business/{bid}/staff/{uid}/toggle')
    def staff_toggle(req:Request,bid:int,uid:int):
        access(req,bid,owner=True)
        with connection() as c:
            cur=c.execute("UPDATE business_members SET enabled=1-enabled WHERE business_id=? AND user_id=? AND role='cashier'",(bid,uid))
            if cur.rowcount!=1: raise HTTPException(404,'Caissier introuvable.')
        flash(req,'Accès caissier mis à jour.'); return redirect(f'/business/{bid}/settings')

    @app.post('/business/{bid}/branding')
    def branding(req:Request,bid:int):
        access(req,bid,owner=True); f=req.state.form; color=str(f.get('color',''))
        back=f'/business/{bid}/settings'
        if not re.fullmatch(r'#[0-9a-fA-F]{6}',color): return refuse(req,'Couleur invalide.',back)
        raw=str(f.get('logo','')); logo=None
        if raw:
            if len(raw)>2800000: return refuse(req,'Logo trop volumineux (2 Mo maximum).',back)
            try:
                blob=base64.b64decode(raw,validate=True)
                with Image.open(io.BytesIO(blob)) as image:
                    if image.format not in ('PNG','JPEG','WEBP') or image.width*image.height>4000000: raise ValueError
                    image=ImageOps.contain(image.convert('RGBA'),(256,256)); buf=io.BytesIO(); image.save(buf,'PNG'); logo=buf.getvalue()
            except (ValueError,OSError,Image.DecompressionBombError,binascii.Error): return refuse(req,'Image PNG/JPEG/WebP invalide.',back)
        with connection() as c:
            if logo is not None or f.get('remove_logo') == '1':
                c.execute('UPDATE businesses SET brand_color=?, logo_png=? WHERE id=?', (color, logo, bid))
            else:
                c.execute('UPDATE businesses SET brand_color=? WHERE id=?', (color, bid))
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
        require(req,'admin'); f=req.state.form; status=str(f.get('status',''))
        if status not in ('trial','active','expired','cancelled'): return refuse(req,'Statut invalide.','/admin/subscriptions')
        try: expiry=valid_date(f['expires_on']) if f.get('expires_on') else None; amount=money(f.get('monthly','0'),True)
        except Invalid as err: return refuse(req,str(err),'/admin/subscriptions')
        with connection() as c:
            if not c.execute('SELECT 1 FROM businesses WHERE id=?',(bid,)).fetchone(): raise HTTPException(404,'Commerce introuvable.')
            c.execute('INSERT INTO subscriptions VALUES(?,?,?,?) ON CONFLICT(business_id) DO UPDATE SET status=excluded.status,expires_on=excluded.expires_on,monthly_centimes=excluded.monthly_centimes',(bid,status,expiry,amount))
        flash(req,'Abonnement enregistré. La suspension reste manuelle.'); return redirect('/admin/subscriptions')

    @app.post('/admin/subscriptions/{bid}/payment')
    def payment(req:Request,bid:int):
        require(req,'admin'); f=req.state.form; ref=str(f.get('reference','')).strip()[:100]; back='/admin/subscriptions'
        try: amount=money(f.get('amount','0')); paid=valid_date(f.get('paid_on',''))
        except Invalid as err: return refuse(req,str(err),back)
        if not ref: return refuse(req,'Référence de paiement obligatoire.',back)
        with connection() as c:
            if not c.execute('SELECT 1 FROM businesses WHERE id=?',(bid,)).fetchone(): raise HTTPException(404,'Commerce introuvable.')
            cur=c.execute('INSERT OR IGNORE INTO subscription_payments(business_id,amount_centimes,reference,paid_on) VALUES(?,?,?,?)',(bid,amount,ref,paid))
            if cur.rowcount!=1: return refuse(req,'Paiement déjà enregistré avec cette référence.',back)
        flash(req,'Paiement manuel enregistré.'); return redirect('/admin/subscriptions')

    @app.get('/account/password')
    def password_page(req:Request):
        require(req); return render(req,'password.html')

    @app.post('/account/password')
    def change_password(req:Request):
        u=require(req); f=req.state.form; pw=str(f.get('new_password',''))
        if not 12<=len(pw)<=256 or pw!=f.get('confirm'):
            return refuse(req,'Nouveau mot de passe : 12 caractères minimum et confirmation identique.','/account/password')
        with connection() as c:
            row = c.execute('SELECT password_hash FROM users WHERE id=? AND session_version=?',
                            (u['id'], u['session_version'])).fetchone()
        if not row or not g['verify_password'](str(f.get('current', '')), row[0]):
            return refuse(req,'Mot de passe actuel incorrect.','/account/password')
        password_hash = g['hash_password'](pw)
        with connection() as c:
            updated = c.execute('UPDATE users SET password_hash=?,session_version=session_version+1 '
                                'WHERE id=? AND session_version=?',
                                (password_hash, u['id'], u['session_version']))
        if updated.rowcount != 1:
            raise HTTPException(409, 'La session a changé. Reconnectez-vous.')
        req.session.clear(); flash(req,'Mot de passe changé. Reconnectez-vous.'); return redirect('/login')
