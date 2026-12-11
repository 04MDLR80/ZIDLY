"""ZIDLY MVP — application locale de démonstration multi-entreprises.
Lancer avec: python app.py --seed-demo ; python app.py
"""
from __future__ import annotations

import hashlib
import getpass
import hmac
import io
import ipaddress
import json
import logging
import zipfile
import subprocess
import tempfile
from urllib.parse import parse_qs, urlsplit
import os
import re
import secrets
import sqlite3
import sys
import time
import unicodedata
from datetime import datetime, timezone, timedelta
from pathlib import Path
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal, InvalidOperation

import qrcode
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from final_modules import decode_image

ROOT = Path(__file__).resolve().parent
INSTANCE = ROOT / 'instance'
INSTANCE.mkdir(exist_ok=True)
DB_PATH = Path(os.getenv('ZIDLY_DB_PATH', INSTANCE / 'zidly.sqlite3'))
DATABASE_URL = os.getenv('DATABASE_URL','').strip()
if DATABASE_URL:
    import psycopg
    from postgres_db import connect as pg_connect, initialize as pg_initialize, make_pool
    from psycopg_pool import PoolTimeout
    INTEGRITY_ERRORS = (sqlite3.IntegrityError, psycopg.IntegrityError)
    DB_OPERATION_ERRORS = (sqlite3.Error, psycopg.Error, PoolTimeout)
else:
    INTEGRITY_ERRORS = (sqlite3.IntegrityError,)
    DB_OPERATION_ERRORS = (sqlite3.Error,)
if os.getenv('RENDER_EXTERNAL_URL') and not os.getenv('ZIDLY_PUBLIC_URL'):
    os.environ['ZIDLY_PUBLIC_URL'] = os.environ['RENDER_EXTERNAL_URL']
PRODUCTION = os.getenv('ZIDLY_ENV') == 'production'
PUBLIC_URL = urlsplit(os.getenv('ZIDLY_PUBLIC_URL', '').strip().rstrip('/'))
if PRODUCTION and (
    len(os.getenv('ZIDLY_SECRET_KEY', '')) < 32 or os.getenv('ZIDLY_HTTPS') != '1'
    or PUBLIC_URL.scheme != 'https' or not PUBLIC_URL.hostname
    or PUBLIC_URL.username is not None or PUBLIC_URL.path or PUBLIC_URL.query or PUBLIC_URL.fragment
):
    raise RuntimeError('Production : clé secrète (32+ caractères), URL HTTPS et ZIDLY_HTTPS=1 obligatoires.')
if PRODUCTION and not DATABASE_URL:
    raise RuntimeError('Production : DATABASE_URL PostgreSQL obligatoire.')
# Nombre de proxys de confiance qui ajoutent l'adresse du visiteur à X-Forwarded-For
# (1 sur Render). 0 : l'application est jointe directement, l'en-tête est ignoré.
try:
    PROXY_HOPS = int(os.getenv('ZIDLY_PROXY_HOPS', '0') or 0)
except ValueError:
    PROXY_HOPS = -1
if not 0 <= PROXY_HOPS <= 5:
    raise RuntimeError('ZIDLY_PROXY_HOPS doit être un entier de 0 à 5.')
KEYFILE = INSTANCE / '.local_session_key'
if os.getenv('ZIDLY_SECRET_KEY'):
    SESSION_SECRET = os.environ['ZIDLY_SECRET_KEY']
elif KEYFILE.exists():
    SESSION_SECRET = KEYFILE.read_text().strip()
else:
    SESSION_SECRET = secrets.token_urlsafe(48)
    KEYFILE.write_text(SESSION_SECRET)
    try: KEYFILE.chmod(0o600)
    except OSError: pass


class JsonLogFormatter(logging.Formatter):
    """Une ligne JSON par événement, lisible dans les journaux de l'hébergeur."""
    def format(self, record):
        entry = {'time': datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec='milliseconds'),
                 'level': record.levelname.lower(), 'event': record.getMessage(),
                 **getattr(record, 'fields', {})}
        if record.exc_info:
            entry['error'] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


log = logging.getLogger('zidly')
if not log.handlers:
    _log_handler = logging.StreamHandler(sys.stdout)
    _log_handler.setFormatter(JsonLogFormatter())
    log.addHandler(_log_handler)
    log.setLevel(logging.INFO)


def log_event(event, level=logging.INFO, **fields):
    # Jamais de mot de passe, d'e-mail, de téléphone ni de code de carte dans les journaux.
    log.log(level, event, extra={'fields': fields})

@asynccontextmanager
async def lifespan(_app):
    global db_pool
    try:
        if DATABASE_URL:
            db_pool = make_pool(DATABASE_URL)
            await run_in_threadpool(db_pool.open, True, 20)
        await run_in_threadpool(startup)
        yield
    finally:
        if db_pool is not None:
            await run_in_threadpool(db_pool.close)
            db_pool = None


app = FastAPI(
    title='ZIDLY | Plateforme de fidélité', version='1.1.0', lifespan=lifespan,
    docs_url=None if PRODUCTION else '/docs', redoc_url=None if PRODUCTION else '/redoc',
    openapi_url=None if PRODUCTION else '/openapi.json',
)
app.mount('/static', StaticFiles(directory=str(ROOT / 'static')), name='static')
templates = Jinja2Templates(directory=str(ROOT / 'templates'))
contact_email = os.getenv('ZIDLY_CONTACT_EMAIL', '').strip()
templates.env.globals['contact_email'] = (
    contact_email if re.fullmatch(r'[-a-zA-Z0-9._+]+@[-a-zA-Z0-9.]+\.[a-zA-Z]{2,}', contact_email) else ''
)
privacy_url = os.getenv('ZIDLY_PRIVACY_URL', '').strip()
try:
    privacy_origin = urlsplit(privacy_url)
    privacy_enabled = (privacy_origin.scheme == 'https' and privacy_origin.hostname
                       and privacy_origin.username is None)
except ValueError:
    privacy_enabled = False
templates.env.globals['privacy_url'] = privacy_url if privacy_enabled else ''

SCHEMA = '''
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS users (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
 password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK(role IN ('admin','merchant','customer')),
 created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS businesses (
 id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, slug TEXT UNIQUE NOT NULL,
 points_per_10mad INTEGER NOT NULL DEFAULT 1 CHECK(points_per_10mad BETWEEN 1 AND 100),
 active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS business_members (
 business_id INTEGER NOT NULL REFERENCES businesses(id),
 user_id INTEGER NOT NULL REFERENCES users(id),
 role TEXT NOT NULL CHECK(role IN ('owner','cashier')),
 PRIMARY KEY (business_id, user_id)
);
CREATE TABLE IF NOT EXISTS customers (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 business_id INTEGER NOT NULL REFERENCES businesses(id),
 name TEXT NOT NULL, phone TEXT,
 linked_user_id INTEGER REFERENCES users(id),
 card_code TEXT NOT NULL UNIQUE,
 claim_hash TEXT UNIQUE,
 points INTEGER NOT NULL DEFAULT 0 CHECK(points >= 0),
 lifetime_points INTEGER NOT NULL DEFAULT 0 CHECK(lifetime_points >= 0),
 created_at TEXT NOT NULL,
 UNIQUE(business_id, phone)
);
CREATE TABLE IF NOT EXISTS rewards (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 business_id INTEGER NOT NULL REFERENCES businesses(id),
 name TEXT NOT NULL, cost INTEGER NOT NULL CHECK(cost > 0),
 active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS dishes (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 business_id INTEGER NOT NULL REFERENCES businesses(id),
 name TEXT NOT NULL,
 points INTEGER NOT NULL CHECK(points BETWEEN 0 AND 1000),
 UNIQUE(business_id, name)
);
CREATE TABLE IF NOT EXISTS ledger (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 business_id INTEGER NOT NULL REFERENCES businesses(id),
 customer_id INTEGER NOT NULL REFERENCES customers(id),
 actor_user_id INTEGER NOT NULL REFERENCES users(id),
 kind TEXT NOT NULL CHECK(kind IN ('earn','redeem')),
 points_delta INTEGER NOT NULL,
 amount_centimes INTEGER,
 reward_id INTEGER REFERENCES rewards(id),
 receipt_ref TEXT,
 created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS unique_business_receipt ON ledger(business_id, receipt_ref)
 WHERE receipt_ref IS NOT NULL AND kind='earn';
CREATE TABLE IF NOT EXISTS ledger_items (
 ledger_id INTEGER NOT NULL REFERENCES ledger(id),
 dish_id INTEGER NOT NULL REFERENCES dishes(id),
 quantity INTEGER NOT NULL CHECK(quantity BETWEEN 1 AND 999),
 name TEXT NOT NULL,
 unit_price_centimes INTEGER,
 unit_points INTEGER NOT NULL,
 line_points INTEGER NOT NULL,
 PRIMARY KEY (ledger_id, dish_id)
);
CREATE INDEX IF NOT EXISTS idx_ledger_business_customer ON ledger(business_id, customer_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_customers_business ON customers(business_id);
CREATE INDEX IF NOT EXISTS idx_ledger_business ON ledger(business_id, created_at);
CREATE INDEX IF NOT EXISTS idx_customers_business_recent ON customers(business_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_customers_wallet ON customers(linked_user_id, business_id);
CREATE INDEX IF NOT EXISTS idx_ledger_customer_activity ON ledger(customer_id, kind, created_at);
CREATE INDEX IF NOT EXISTS idx_ledger_business_recent ON ledger(business_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_rewards_business_active ON rewards(business_id, active, cost);
CREATE TABLE IF NOT EXISTS auth_rate_limits (
 bucket TEXT NOT NULL, window_start INTEGER NOT NULL, attempts INTEGER NOT NULL,
 PRIMARY KEY (bucket, window_start)
);
CREATE INDEX IF NOT EXISTS idx_auth_rate_window ON auth_rate_limits(window_start);
'''

# Colonnes ajoutées sans toucher aux lignes existantes (SQLite et PostgreSQL).
# Les plats déjà créés gardent un prix vide (« à compléter ») et restent actifs.
ADDED_COLUMNS = [
    ('dishes', 'description', 'TEXT'),
    ('dishes', 'price_centimes', 'INTEGER CHECK(price_centimes >= 0)'),
    ('dishes', 'active', 'INTEGER NOT NULL DEFAULT 1'),
    ('ledger', 'idempotency_key', 'TEXT'),
    # Nom de la récompense au moment de l'échange (l'historique ne suit pas les renommages).
    ('ledger', 'reward_name', 'TEXT'),
]
# Clé aléatoire d'un formulaire de points : un double envoi n'est enregistré qu'une fois.
IDEMPOTENCY_KEY = re.compile(r'[A-Za-z0-9_-]{20,64}')
IDEMPOTENCY_INDEX = ('CREATE UNIQUE INDEX IF NOT EXISTS unique_business_idempotency '
                     'ON ledger(business_id, idempotency_key) WHERE idempotency_key IS NOT NULL')

db_pool = None


@contextmanager
def connection():
    if DATABASE_URL:
        with pg_connect(DATABASE_URL, db_pool) as c:
            yield c
        return
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    try:
        yield conn
    finally:
        conn.close()

def init_db():
    with connection() as c:
        if DATABASE_URL:
            pg_initialize(c, SCHEMA, ADDED_COLUMNS + [('dishes', 'image_jpeg', 'BYTEA')], IDEMPOTENCY_INDEX)
            return
        c.executescript(SCHEMA)
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('BEGIN IMMEDIATE')
        for table, col, spec in [('businesses','brand_color',"TEXT NOT NULL DEFAULT '#16a34a'"),('businesses','logo_png','BLOB'),('business_members','enabled','INTEGER NOT NULL DEFAULT 1'),('users','session_version','INTEGER NOT NULL DEFAULT 0'),
                                 *ADDED_COLUMNS, ('dishes','image_jpeg','BLOB')]:
            if col not in {r['name'] for r in c.execute(f'PRAGMA table_info({table})')}:
                c.execute(f'ALTER TABLE {table} ADD COLUMN {col} {spec}')
        c.execute(IDEMPOTENCY_INDEX)
        c.execute("CREATE TABLE IF NOT EXISTS reversals (ledger_id INTEGER PRIMARY KEY REFERENCES ledger(id), actor_user_id INTEGER NOT NULL REFERENCES users(id), reason TEXT NOT NULL, created_at TEXT NOT NULL)")
        c.execute("CREATE TABLE IF NOT EXISTS subscriptions (business_id INTEGER PRIMARY KEY REFERENCES businesses(id), status TEXT NOT NULL DEFAULT 'trial', expires_on TEXT, monthly_centimes INTEGER NOT NULL DEFAULT 0)")
        c.execute("CREATE TABLE IF NOT EXISTS subscription_payments (id INTEGER PRIMARY KEY, business_id INTEGER NOT NULL REFERENCES businesses(id), amount_centimes INTEGER NOT NULL CHECK(amount_centimes>0), reference TEXT NOT NULL, paid_on TEXT NOT NULL, UNIQUE(business_id,reference))")
        c.execute('COMMIT')

def startup():
    init_db()
    if PRODUCTION:
        with connection() as c:
            if c.execute("SELECT 1 FROM users WHERE email LIKE '%@demo.zidly.local'").fetchone():
                raise RuntimeError('Utilisez une base de production sans comptes de démonstration.')

def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')

def hash_password(password):
    salt = secrets.token_bytes(16)
    iterations = 350_000
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, iterations)
    return f'pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}'

def verify_password(password, stored):
    try:
        algo, count, salt, value = stored.split('$')
        if algo != 'pbkdf2_sha256': return False
        expected = hashlib.pbkdf2_hmac('sha256', password.encode(), bytes.fromhex(salt), int(count))
        return hmac.compare_digest(expected, bytes.fromhex(value))
    except (ValueError, TypeError):
        return False

def flash(request, message, level='success'):
    request.session['flash'] = {'text':message, 'level':level}

def redirect(path):
    return RedirectResponse(path, status_code=303)

# Pages internes vers lesquelles la connexion peut renvoyer (jamais une URL externe).
SAFE_NEXT = re.compile(
    r'/(?:join/[a-z0-9-]{1,100}|wallet(?:/card/\d{1,12}|/claim)?'
    r'|business(?:/\d{1,12}(?:/(?:cashier|customers(?:/\d{1,12})?|rewards|settings|transactions|join-qr|scanner|products))?)?'
    r'|admin(?:/subscriptions)?|account/password)'
)


def safe_next(value):
    # Prevent open redirects: only a known internal page path, without query string.
    return value if isinstance(value, str) and SAFE_NEXT.fullmatch(value) else ''


def next_for_role(path, role):
    # Ne renvoie vers la page demandée que si elle correspond au type de compte.
    if not path:
        return ''
    if path.startswith(('/join/', '/wallet')):
        return path if role == 'customer' else ''
    if path.startswith('/business'):
        return path if role == 'merchant' else ''
    if path.startswith('/admin'):
        return path if role == 'admin' else ''
    return path

def base_url(req):
    # On the PC: localhost. For phone QR demo: set ZIDLY_PUBLIC_URL to reachable LAN/HTTPS origin.
    url=os.getenv('ZIDLY_PUBLIC_URL','').strip().rstrip('/')
    if url and urlsplit(url).scheme in ('http','https') and urlsplit(url).netloc:
        return url
    return str(req.base_url).rstrip('/')

def wallet_config():
    google=(bool(os.getenv('ZIDLY_GOOGLE_ISSUER_ID')) and
       bool(os.getenv('ZIDLY_GOOGLE_SERVICE_ACCOUNT_FILE')) and
       Path(os.getenv('ZIDLY_GOOGLE_SERVICE_ACCOUNT_FILE','__missing__')).is_file() and
       base_public_https())
    apple=(all(os.getenv(k) for k in ('ZIDLY_APPLE_PASS_TYPE_ID','ZIDLY_APPLE_TEAM_ID','ZIDLY_APPLE_CERT_FILE','ZIDLY_APPLE_KEY_FILE','ZIDLY_APPLE_WWDR_FILE')) and
      all(Path(os.getenv(k)).is_file() for k in ('ZIDLY_APPLE_CERT_FILE','ZIDLY_APPLE_KEY_FILE','ZIDLY_APPLE_WWDR_FILE')))
    return {'google':bool(google),'apple':bool(apple)}

def base_public_https():
    return os.getenv('ZIDLY_PUBLIC_URL','').strip().startswith('https://')


def current_user(req):
    if hasattr(req.state, 'current_user'):
        return req.state.current_user
    uid = req.session.get('uid')
    if not uid: return None
    with connection() as c:
        row = c.execute('SELECT id,name,email,role,session_version FROM users WHERE id=?', (uid,)).fetchone()
    req.state.current_user = dict(row) if row and row['session_version'] == req.session.get('sv', 0) else None
    return req.state.current_user

def require(req, role=None):
    user = current_user(req)
    if not user:
        raise HTTPException(401, 'Veuillez vous connecter.')
    if role and user['role'] != role:
        raise HTTPException(403, 'Accès non autorisé pour ce compte.')
    return user

def business_access(req, bid, owner=False):
    user = require(req, 'merchant')
    with connection() as c:
        row = c.execute('''SELECT b.*, bm.role AS member_role FROM businesses b JOIN business_members bm
           ON bm.business_id=b.id WHERE b.id=? AND bm.user_id=? AND bm.enabled=1 AND b.active=1''', (bid, user['id'])).fetchone()
    if not row: raise HTTPException(403, 'Ce commerce ne vous appartient pas.')
    if owner and row['member_role'] != 'owner': raise HTTPException(403, 'Réservé au propriétaire.')
    return user, dict(row)

def render(req, template, **vars):
    if not req.session.get('csrf'):
        req.session['csrf'] = secrets.token_urlsafe(24)
    return templates.TemplateResponse(req, template, {
        'user': current_user(req), 'flash': req.session.pop('flash', None),
        'csrf':req.session['csrf'], 'path':req.url.path, 'production':PRODUCTION, **vars})

@app.middleware('http')
async def check_form(req, call_next):
    if req.method in {'POST', 'PUT', 'PATCH', 'DELETE'}:
        content_type = req.headers.get('content-type', '').split(';', 1)[0].strip().lower()
        body = bytearray()
        # Logo et photo de produit : image en base64, 2 Mo maximum avant encodage.
        limit = 8_500_000 if re.fullmatch(r'/business/\d+/(branding|dishes)', req.url.path) else 65_536
        async for chunk in req.stream():
            if len(body) + len(chunk) > limit:
                return HTMLResponse('Formulaire trop volumineux.', status_code=413)
            body.extend(chunk)
        if body and content_type != 'application/x-www-form-urlencoded':
            return HTMLResponse('Format de formulaire indisponible.', status_code=415)
        try:
            max_fields = 2048 if re.fullmatch(r'/business/\d+/(earn|sale/review)', req.url.path) else 64
            fields = parse_qs(body.decode('utf-8'), keep_blank_values=True, max_num_fields=max_fields)
        except ValueError:
            return HTMLResponse('Formulaire invalide.', status_code=400)
        token = req.session.get('csrf', '')
        csrf = fields.get('csrf', [''])[-1]
        if not token or not hmac.compare_digest(csrf.encode(), token.encode()):
            return HTMLResponse('Formulaire expiré ou jeton CSRF invalide. Rechargez la page.', status_code=403)
        req.state.form = {name: values[-1] for name, values in fields.items()}
    return await call_next(req)


@app.middleware('http')
async def security_headers(req, call_next):
    return apply_security_headers(req, await call_next(req))


def apply_security_headers(req, response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Permissions-Policy'] = 'camera=(self), microphone=(), geolocation=()'
    if not req.url.path.startswith('/static/'):
        response.headers.setdefault('Cache-Control', 'no-store')
    if not req.url.path.startswith(('/docs', '/redoc')):
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'; form-action 'self'"
        )
    if PRODUCTION:
        response.headers['Strict-Transport-Security'] = 'max-age=31536000'
    return response


@app.middleware('http')
async def request_log(req, call_next):
    # Une ligne par requête : méthode, chemin sans paramètres (ils peuvent contenir un
    # nom ou un téléphone recherché), statut, durée et identifiant à citer au support.
    req.state.request_id = secrets.token_hex(8)
    started = time.perf_counter()
    try:
        response = await call_next(req)
    except Exception:
        log_request(req, 500, started)
        raise
    response.headers['X-Request-ID'] = req.state.request_id
    log_request(req, response.status_code, started)
    return response


def log_request(req, status, started):
    if req.url.path.startswith('/static/') or req.url.path == '/health':
        return
    log_event('request', logging.WARNING if status >= 500 else logging.INFO, method=req.method,
              path=req.url.path, status=status, ms=round((time.perf_counter() - started) * 1000, 1),
              request_id=req.state.request_id)


app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET,
                   same_site='lax', https_only=os.getenv('ZIDLY_HTTPS', '') == '1',
                   session_cookie='zidly_session', max_age=86400 * 7)
if PRODUCTION:
    allowed_hosts = [PUBLIC_URL.hostname]
    if os.getenv('RENDER_EXTERNAL_HOSTNAME'):
        allowed_hosts.append(os.environ['RENDER_EXTERNAL_HOSTNAME'])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)


@app.exception_handler(HTTPException)
async def handle_http_error(req, exc):
    # Une page HTML privée ouverte sans session renvoie vers la connexion.
    # Les images, exports et appels non HTML gardent la réponse 401.
    if exc.status_code == 401 and 'text/html' in req.headers.get('accept', ''):
        flash(req, str(exc.detail), 'error')
        target = safe_next(req.url.path) if req.method == 'GET' else ''
        return redirect('/login' + (f'?next={target}' if target else ''))
    return templates.TemplateResponse(req, 'error.html', {
        'user':await run_in_threadpool(current_user, req), 'message':str(exc.detail), 'code':exc.status_code,
        'production':PRODUCTION,
        'flash':None,'csrf':req.session.get('csrf',''), 'path':req.url.path}, status_code=exc.status_code)


@app.exception_handler(Exception)
async def handle_unexpected_error(req, exc):
    # Le détail technique va dans le journal, jamais à l'écran. La page ne lit pas la
    # base : elle s'affiche même si la base de données est indisponible.
    reference = getattr(req.state, 'request_id', None) or secrets.token_hex(8)
    unavailable = isinstance(exc, DB_OPERATION_ERRORS)
    log.error('request.error', exc_info=exc, extra={'fields': {
        'request_id': reference, 'method': req.method, 'path': req.url.path, 'type': type(exc).__name__}})
    response = templates.TemplateResponse(req, 'error.html', {
        'user': None, 'flash': None, 'csrf': '', 'path': req.url.path, 'production': PRODUCTION,
        'code': 503 if unavailable else 500, 'reference': reference,
        'message': ('Le service est momentanément indisponible. Réessayez dans un instant.' if unavailable else
                    'Une erreur inattendue s’est produite. Avant de refaire une opération de points, '
                    'vérifiez l’historique du client pour ne pas la compter deux fois.')},
        status_code=503 if unavailable else 500)
    response.headers['X-Request-ID'] = reference
    return apply_security_headers(req, response)

@app.get('/', response_class=HTMLResponse)
def home(req:Request):
    return render(req,'home.html')

@app.get('/login', response_class=HTMLResponse)
def login_page(req:Request):
    return render(req,'login.html',next_path=safe_next(req.query_params.get('next','')))

AUTH_WINDOW_SECONDS = 600


def login_bucket(value):
    return hmac.new(SESSION_SECRET.encode(), value.encode(), hashlib.sha256).hexdigest()


def reserve_login(c, bucket, window, limit):
    row = c.execute('''INSERT INTO auth_rate_limits(bucket, window_start, attempts) VALUES(?,?,1)
        ON CONFLICT(bucket, window_start) DO UPDATE SET attempts=auth_rate_limits.attempts+1
        WHERE auth_rate_limits.attempts < ? RETURNING attempts''', (bucket, window, limit)).fetchone()
    return row is not None


# Créations par adresse IP et par fenêtre de 10 minutes. La limite express est
# comptée par commerce, pour rester large sur un Wi-Fi de restaurant partagé.
SIGNUP_LIMITS = {'express': 40, 'account': 30}
SIGNUP_LIMIT_MESSAGE = 'Trop d’inscriptions depuis ce réseau. Réessayez dans quelques minutes.'


def rate_window():
    timestamp = int(time.time())
    return timestamp - timestamp % AUTH_WINDOW_SECONDS


def forwarded_hops(req):
    return [h.strip() for h in ','.join(req.headers.getlist('x-forwarded-for')).split(',') if h.strip()]


def client_ip(req):
    # Adresse du visiteur pour les limites d'essais. Derrière un proxy, on lit l'adresse
    # ajoutée par le proxy de confiance, en partant de la droite : ce que le visiteur
    # écrit lui-même à gauche de X-Forwarded-For est ignoré.
    if PROXY_HOPS:
        hops = forwarded_hops(req)
        if len(hops) >= PROXY_HOPS:
            try:
                return str(ipaddress.ip_address(hops[-PROXY_HOPS]))
            except ValueError:
                pass
    return req.client.host if req.client else 'unknown'


def signup_allowed(req, scope, key=''):
    host = client_ip(req)
    window = rate_window()
    with connection() as c:
        c.execute('DELETE FROM auth_rate_limits WHERE window_start < ?', (window,))
        allowed = reserve_login(c, login_bucket(f'{scope}:{host}:{key}'), window, SIGNUP_LIMITS[scope])
    if not allowed:
        log_event('auth.rate_limited', logging.WARNING, scope=f'signup-{scope}')
    return allowed


def attempt_allowed(key, limit):
    # Compte un essai dans la fenêtre de 10 minutes ; False une fois la limite atteinte.
    with connection() as c:
        return reserve_login(c, login_bucket(key), rate_window(), limit)


# Essais de connexion par fenêtre de 10 minutes. La limite « account » ne dépend pas
# de l'adresse IP : changer d'adresse à chaque essai ne donne pas d'essais en plus.
LOGIN_LIMITS = {'ip': 80, 'ip_account': 8, 'account': 20}
TOO_MANY_ATTEMPTS = 'Trop de tentatives. Réessayez dans quelques minutes.'


def too_many_attempts(window):
    return HTMLResponse(TOO_MANY_ATTEMPTS, status_code=429,
                        headers={'Retry-After': str(max(1, window + AUTH_WINDOW_SECONDS - int(time.time())))})


DUMMY_PASSWORD_HASH = 'pbkdf2_sha256$350000$' + '00' * 16 + '$' + '00' * 32
@app.post('/login')
def login(req:Request):
    f = req.state.form
    email = str(f.get('email','')).strip().lower()
    password = str(f.get('password',''))
    next_path=safe_next(str(f.get('next','')))
    host = client_ip(req)
    window = rate_window()
    ip_bucket = login_bucket(f'ip:{host}')
    ip_account_bucket = login_bucket(f'login:{host}:{email[:190]}')
    account_bucket = login_bucket(f'account:{email[:190]}')
    with connection() as c:
        c.execute('DELETE FROM auth_rate_limits WHERE window_start < ?', (window,))
        allowed = (reserve_login(c, ip_bucket, window, LOGIN_LIMITS['ip'])
                   and reserve_login(c, ip_account_bucket, window, LOGIN_LIMITS['ip_account'])
                   and reserve_login(c, account_bucket, window, LOGIN_LIMITS['account']))
        if allowed:
            row = c.execute('SELECT * FROM users WHERE email=?', (email,)).fetchone()
    if not allowed:
        log_event('auth.rate_limited', logging.WARNING, scope='login')
        return too_many_attempts(window)
    valid = len(password) <= 1024 and verify_password(password, row['password_hash'] if row else DUMMY_PASSWORD_HASH)
    if not row or not valid:
        log_event('auth.login_failed', logging.WARNING)
        flash(req,'Identifiants incorrects.','error')
        return redirect('/login')
    with connection() as c:
        c.execute('DELETE FROM auth_rate_limits WHERE bucket IN (?,?) AND window_start=?',
                  (ip_account_bucket, account_bucket, window))
    # forwarded_hops : nombre d'adresses reçues (jamais les adresses). Pour un visiteur
    # ordinaire, il doit être égal à ZIDLY_PROXY_HOPS ; sinon, ajuster ce réglage.
    log_event('auth.login', user_id=row['id'], role=row['role'], forwarded_hops=len(forwarded_hops(req)))
    req.session.clear()
    req.session['uid'] = row['id']
    req.session['sv'] = row['session_version']
    req.session['csrf'] = secrets.token_urlsafe(24)
    home = '/admin' if row['role']=='admin' else '/business' if row['role']=='merchant' else '/wallet'
    return redirect(next_for_role(next_path, row['role']) or home)

@app.post('/logout')
def logout(req:Request):
    req.session.clear()
    return redirect('/')

@app.get('/register', response_class=HTMLResponse)
def register_page(req:Request):
    return render(req,'register.html')

@app.post('/register')
def register(req:Request):
    f=req.state.form
    name=str(f.get('name','')).strip()[:80]
    email=str(f.get('email','')).strip().lower()[:190]
    password=str(f.get('password',''))
    if len(name)<2 or not re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$',email) or not 10 <= len(password) <= 1024:
        flash(req,'Nom, adresse email valide et mot de passe de 10 caractères minimum requis.','error')
        return redirect('/register')
    if not signup_allowed(req, 'account'):
        flash(req, SIGNUP_LIMIT_MESSAGE, 'error')
        return redirect('/register')
    password_hash = hash_password(password)
    with connection() as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            cur=c.execute('INSERT INTO users(name,email,password_hash,role,created_at) VALUES (?,?,?,?,?)',
                      (name,email,password_hash,'customer',now()))
            c.execute('COMMIT')
        except INTEGRITY_ERRORS:
            c.execute('ROLLBACK')
            flash(req,'Cette adresse est déjà utilisée.','error')
            return redirect('/register')
    req.session.clear()
    req.session['uid']=cur.lastrowid
    req.session['csrf']=secrets.token_urlsafe(24)
    return redirect('/wallet')

@app.get('/admin', response_class=HTMLResponse)
def admin(req:Request):
    require(req,'admin')
    with connection() as c:
        companies=[dict(x) for x in c.execute('''SELECT b.*,u.name owner_name,u.email owner_email,
              (SELECT COUNT(*) FROM customers x WHERE x.business_id=b.id) customer_count,
              (SELECT COUNT(*) FROM ledger l WHERE l.business_id=b.id) transaction_count
            FROM businesses b LEFT JOIN business_members bm ON bm.business_id=b.id AND bm.role='owner'
            LEFT JOIN users u ON u.id=bm.user_id ORDER BY b.id DESC''')]
        stats={ 'businesses':c.execute('SELECT COUNT(*) FROM businesses').fetchone()[0],
                'customers':c.execute('SELECT COUNT(*) FROM customers').fetchone()[0],
                'purchases':c.execute("SELECT COUNT(*) FROM ledger WHERE kind='earn' AND id NOT IN (SELECT ledger_id FROM reversals)").fetchone()[0],
                'rewards':c.execute("SELECT COUNT(*) FROM ledger WHERE kind='redeem' AND id NOT IN (SELECT ledger_id FROM reversals)").fetchone()[0]}
    return render(req,'admin.html',companies=companies,stats=stats)

def slugify(name):
    # « Crêperie L'Étoile » -> « creperie-l-etoile » : lien d'inscription lisible.
    plain = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode('ascii')
    slug = re.sub(r'[^a-z0-9]+', '-', plain.lower()).strip('-')[:60].strip('-')
    return slug or 'commerce'


def unique_slug(c, name):
    # Appelée dans la transaction de création : le lien existant d'un commerce ne change jamais.
    base = slugify(name)
    slug, n = base, 2
    while c.execute('SELECT 1 FROM businesses WHERE slug=?', (slug,)).fetchone():
        slug, n = f'{base}-{n}', n + 1
    return slug


@app.post('/admin/create-business')
def admin_create_business(req:Request):
    require(req,'admin')
    f=req.state.form
    name=str(f.get('business_name','')).strip()[:100]
    owner_name=str(f.get('owner_name','')).strip()[:80]
    email=str(f.get('owner_email','')).strip().lower()[:190]
    pw=str(f.get('password',''))
    if len(name)<2 or len(owner_name)<2 or not 10 <= len(pw) <= 1024 or not re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$',email):
        flash(req,'Renseignez les champs correctement (mot de passe : 10 caractères min).','error')
        return redirect('/admin')
    password_hash = hash_password(pw)
    try:
        with connection() as c:
            c.execute('BEGIN IMMEDIATE')
            uid=c.execute('INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)',
                 (owner_name,email,password_hash,'merchant',now())).lastrowid
            bid=c.execute('INSERT INTO businesses(name,slug,created_at) VALUES (?,?,?)',
                 (name,unique_slug(c,name),now())).lastrowid
            c.execute('INSERT INTO business_members(business_id,user_id,role) VALUES (?,?,?)',(bid,uid,'owner'))
            for reward,cost in [('Boisson offerte',15),('Dessert offert',30),('Menu offert',60)]:
                c.execute('INSERT INTO rewards(business_id,name,cost) VALUES (?,?,?)',(bid,reward,cost))
            c.execute('COMMIT')
    except INTEGRITY_ERRORS:
        flash(req,'Email déjà utilisé. Utilisez une nouvelle adresse pour ce compte démonstration.','error')
        return redirect('/admin')
    flash(req,f'Commerce « {name} » créé. Le propriétaire peut maintenant se connecter.')
    return redirect('/admin')

@app.post('/admin/toggle/{bid}')
def admin_toggle(req:Request,bid:int):
    require(req,'admin')
    with connection() as c:
        c.execute('UPDATE businesses SET active=1-active WHERE id=?',(bid,))
    flash(req,'Statut du commerce mis à jour.')
    return redirect('/admin')

@app.get('/business', response_class=HTMLResponse)
def business_home(req:Request):
    u=require(req,'merchant')
    with connection() as c:
        rows=[dict(r) for r in c.execute('''SELECT b.*,bm.role member_role FROM businesses b
             JOIN business_members bm ON bm.business_id=b.id WHERE bm.user_id=? AND bm.enabled=1 AND b.active=1''',(u['id'],))]
    if len(rows)==1: return redirect('/business/'+str(rows[0]['id'])+('/cashier' if rows[0]['member_role']=='cashier' else ''))
    return render(req,'business_list.html',companies=rows)

@app.get('/business/{bid}', response_class=HTMLResponse)
def business_dashboard(req:Request,bid:int):
    u,b=business_access(req,bid,owner=True)
    with connection() as c:
        stats={
         'customers':c.execute('SELECT COUNT(*) FROM customers WHERE business_id=?',(bid,)).fetchone()[0],
         'points':c.execute('SELECT COALESCE(SUM(points),0) FROM customers WHERE business_id=?',(bid,)).fetchone()[0],
         'orders':c.execute("SELECT COUNT(*) FROM ledger WHERE business_id=? AND kind='earn' AND id NOT IN (SELECT ledger_id FROM reversals)",(bid,)).fetchone()[0],
         'redemptions':c.execute("SELECT COUNT(*) FROM ledger WHERE business_id=? AND kind='redeem' AND id NOT IN (SELECT ledger_id FROM reversals)",(bid,)).fetchone()[0],
        }
        recent=[dict(r) for r in c.execute('''SELECT l.*,c.name customer_name, u.name actor_name, EXISTS(SELECT 1 FROM reversals r WHERE r.ledger_id=l.id) reversed FROM ledger l
          JOIN customers c ON c.id=l.customer_id JOIN users u ON u.id=l.actor_user_id
          WHERE l.business_id=? ORDER BY l.id DESC LIMIT 12''',(bid,))]
        cutoff=(datetime.now(timezone.utc).date()-timedelta(days=6)).isoformat()
        daily_rows=c.execute('''SELECT substr(created_at,1,10) AS sale_day, COUNT(*) AS cnt FROM ledger
                 WHERE business_id=? AND kind='earn' AND id NOT IN (SELECT ledger_id FROM reversals) AND created_at>=?
                 GROUP BY substr(created_at,1,10)''',(bid,cutoff)).fetchall()
    daily_counts={r['sale_day']:r['cnt'] for r in daily_rows}
    today=datetime.now(timezone.utc).date()
    max_count=max([r['cnt'] for r in daily_rows],default=1)
    weekdays=['Lun','Mar','Mer','Jeu','Ven','Sam','Dim']
    daily=[]
    for back in range(6,-1,-1):
        d=today-timedelta(days=back)
        count=daily_counts.get(d.isoformat(),0)
        daily.append({'date':d.isoformat(),'label':weekdays[d.weekday()],
                      'count':count,'height':round(count/max_count*100) if count else 0})
    stats['week_orders']=sum(x['count'] for x in daily)
    with connection() as c:
        stats.update(dict(c.execute("SELECT COUNT(DISTINCT customer_id) buyers, COALESCE(SUM(amount_centimes),0)/100.0 turnover, COALESCE(AVG(amount_centimes),0)/100.0 basket FROM ledger WHERE business_id=? AND kind='earn' AND id NOT IN (SELECT ledger_id FROM reversals)",(bid,)).fetchone()))
        stats['repeat']=c.execute("SELECT COUNT(*) FROM (SELECT customer_id FROM ledger WHERE business_id=? AND kind='earn' AND id NOT IN (SELECT ledger_id FROM reversals) GROUP BY customer_id HAVING COUNT(*)>=2) AS repeat_customers",(bid,)).fetchone()[0]
        stats['inactive']=c.execute("SELECT COUNT(*) FROM customers c WHERE c.business_id=? AND c.created_at < ? AND NOT EXISTS (SELECT 1 FROM ledger l WHERE l.customer_id=c.id AND l.kind='earn' AND l.created_at>=? AND l.id NOT IN (SELECT ledger_id FROM reversals))",(bid,(datetime.now(timezone.utc)-timedelta(days=30)).strftime('%Y-%m-%d'),(datetime.now(timezone.utc)-timedelta(days=30)).strftime('%Y-%m-%d'))).fetchone()[0]
        dishes = list(c.execute('SELECT name,points FROM dishes WHERE business_id=? AND active=1 ORDER BY name', (bid,)))
    return render(req,'business.html',business=b,stats=stats,recent=recent,daily=daily,dishes=dishes)

@app.get('/business/{bid}/scan')
def scan_personal_card(req:Request,bid:int,code:str='',mode:str=''):
    # Le scan identifie uniquement le client; seul l'achat validé crédite les points.
    user,business=business_access(req,bid)
    # Depuis la page « Scanner QR », on y revient avec la carte du client.
    origin=f'/business/{bid}/scanner' if mode=='sale' else f'/business/{bid}/cashier'
    card=code.strip().upper()[:90]
    if not re.fullmatch(r'ZDL-[A-Z0-9-]{8,48}',card):
        flash(req,'QR invalide : scannez le code personnel ZIDLY du consommateur.','error')
        return redirect(origin)
    with connection() as c:
        row=c.execute('SELECT id,card_code FROM customers WHERE business_id=? AND card_code=?',(bid,card)).fetchone()
    if not row:
        flash(req,'Carte introuvable dans ce restaurant. Vérifiez le QR présenté.','error')
        return redirect(origin)
    if mode=='sale':
        return redirect(f'{origin}?cid={row["id"]}')
    return redirect(f'/business/{bid}/cashier?q={card}')

@app.get('/business/{bid}/cashier', response_class=HTMLResponse)
def cashier(req:Request,bid:int, q:str='', cid:int|None=Query(default=None, gt=0)):
    u,b=business_access(req,bid)
    q=q.strip()[:80]
    with connection() as c:
        if cid is not None:
            # Client choisi explicitement (après un crédit, un échange ou un clic) : jamais ambigu.
            found=[dict(row) for row in c.execute('SELECT * FROM customers WHERE business_id=? AND id=?',(bid,cid))]
        elif q:
            # Même recherche que le répertoire : insensible à la casse sur PostgreSQL, % et _ littéraux.
            pattern='%'+q.lower().replace('!','!!').replace('%','!%').replace('_','!_')+'%'
            found=[dict(row) for row in c.execute('''SELECT * FROM customers WHERE business_id=? AND
            (LOWER(name) LIKE ? ESCAPE '!' OR phone LIKE ? ESCAPE '!' OR LOWER(card_code) LIKE ? ESCAPE '!'
             OR CAST(id AS TEXT)=?) ORDER BY id DESC LIMIT 25''',
            (bid,pattern,pattern,pattern,q))]
        else:
            found=[dict(row) for row in c.execute('SELECT * FROM customers WHERE business_id=? ORDER BY id DESC LIMIT 8',(bid,))]
        rewards=[dict(row) for row in c.execute('SELECT * FROM rewards WHERE business_id=? AND active=1 ORDER BY cost',(bid,))]
        dishes = list(c.execute('SELECT id,name,points,price_centimes FROM dishes WHERE business_id=? AND active=1 ORDER BY name', (bid,))) if len(found) == 1 else []
    return render(req,'cashier.html',business=b,found=found,rewards=rewards,dishes=dishes,search=q,
                  scanned=(len(found)==1 and q.upper()==found[0]['card_code']),redeem_key=secrets.token_urlsafe(24))

@app.post('/business/{bid}/customers/new')
def add_customer(req:Request,bid:int):
    u,b=business_access(req,bid)
    f=req.state.form
    name=str(f.get('name','')).strip()[:80]
    phone=re.sub(r'[^0-9+]','',str(f.get('phone','')))[:20] or None
    if len(name)<2:
        flash(req,'Entrez le nom du client.','error')
        return redirect(f'/business/{bid}/cashier')
    card='ZDL-'+secrets.token_hex(7).upper()
    claim='ZIDLY-'+secrets.token_urlsafe(16)
    try:
        with connection() as c:
            cid=c.execute('INSERT INTO customers(business_id,name,phone,card_code,claim_hash,created_at) VALUES(?,?,?,?,?,?)',
                      (bid,name,phone,card,hashlib.sha256(claim.encode()).hexdigest(),now())).lastrowid
    except INTEGRITY_ERRORS:
        flash(req,'Ce numéro figure déjà parmi les clients de ce commerce.','error')
        return redirect(f'/business/{bid}/cashier')
    flash(req,f'Client créé ! Carte : {card} | Code de liaison à transmettre au client : {claim} (affiché une seule fois).')
    return redirect(f'/business/{bid}/cashier?cid={cid}')

@app.post('/business/{bid}/earn')
def earn_points(req:Request,bid:int):
    if req.state.form.get('credit_mode') == 'dishes':
        # Le crédit par produits passe par le récapitulatif puis la confirmation.
        # 307 : le navigateur renvoie le même formulaire (jeton CSRF compris).
        return RedirectResponse(f'/business/{bid}/sale/review', status_code=307)
    u,b=business_access(req,bid)
    f=req.state.form
    try: cid=int(f.get('customer_id',0))
    except ValueError: raise HTTPException(400,'Informations invalides.')
    # Après l'opération, la caisse reste sur ce client (succès comme erreur).
    back=f'/business/{bid}/cashier?cid={cid}' if cid>0 else f'/business/{bid}/cashier'
    try:
        amount=Decimal(str(f.get('amount','')).replace(',','.'))
        if not amount.is_finite() or not Decimal('0.01') <= amount <= Decimal('100000'): raise ValueError
        centimes=int((amount*100).quantize(Decimal('1')))
    except (ValueError,InvalidOperation):
        flash(req,'Montant invalide.','error'); return redirect(back)
    receipt=str(f.get('receipt_ref','')).strip()[:60] or None
    if not receipt:
        flash(req,'Référence de ticket obligatoire.','error'); return redirect(back)
    with connection() as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute('SELECT id FROM customers WHERE business_id=? AND id=?',(bid,cid)).fetchone()
            if not row:
                c.execute('ROLLBACK');raise HTTPException(404,'Client introuvable dans ce commerce.')
            earned = (centimes * b['points_per_10mad']) // 1000
            if not 1 <= earned <= 100000:
                c.execute('ROLLBACK')
                flash(req, 'La commande doit rapporter entre 1 et 100 000 points.', 'error')
                return redirect(back)
            c.execute('UPDATE customers SET points=points+?, lifetime_points=lifetime_points+? WHERE id=?',(earned,earned,cid))
            c.execute('''INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,amount_centimes,receipt_ref,created_at)
               VALUES (?,?,?,?,?,?,?,?)''',(bid,cid,u['id'],'earn',earned,centimes,receipt,now()))
            c.execute('COMMIT')
        except INTEGRITY_ERRORS:
            c.execute('ROLLBACK')
            flash(req,'Cette référence de ticket a déjà été enregistrée. Aucun point ajouté.','error')
            return redirect(back)
    flash(req,f'Commande validée : +{earned} points crédités.')
    return redirect(back)

@app.post('/business/{bid}/redeem')
def redeem_points(req:Request,bid:int):
    u,b=business_access(req,bid)
    f=req.state.form
    try: cid=int(f.get('customer_id','0')); rid=int(f.get('reward_id','0'))
    except ValueError: raise HTTPException(400,'Informations invalides.')
    back=f'/business/{bid}/cashier?cid={cid}' if cid>0 else f'/business/{bid}/cashier'
    key=str(f.get('key',''))
    if not IDEMPOTENCY_KEY.fullmatch(key):
        flash(req,'Formulaire expiré : rechargez la page puis recommencez. Aucun point débité.','error')
        return redirect(back)
    duplicate='Cet échange était déjà enregistré : aucun point débité en double.'
    with connection() as c:
        try:
            c.execute('BEGIN IMMEDIATE')
            done=c.execute('SELECT customer_id FROM ledger WHERE business_id=? AND idempotency_key=?',(bid,key)).fetchone()
            if done:
                c.execute('ROLLBACK')
                if done['customer_id']!=cid: raise HTTPException(409,'Ce formulaire concerne un autre client.')
                log_event('redeem.duplicate', business_id=bid, user_id=u['id'])
                flash(req,duplicate); return redirect(back)
            reward=c.execute('SELECT * FROM rewards WHERE id=? AND business_id=? AND active=1',(rid,bid)).fetchone()
            if not reward:
                c.execute('ROLLBACK');raise HTTPException(404,'Récompense introuvable.')
            cur=c.execute('UPDATE customers SET points=points-? WHERE id=? AND business_id=? AND points>=?',
                          (reward['cost'],cid,bid,reward['cost']))
            if cur.rowcount!=1:
                c.execute('ROLLBACK')
                flash(req,'Points insuffisants ou client introuvable.','error')
                return redirect(back)
            c.execute('''INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,reward_id,reward_name,idempotency_key,created_at)
                VALUES (?,?,?,?,?,?,?,?,?)''',(bid,cid,u['id'],'redeem',-reward['cost'],rid,reward['name'],key,now()))
            c.execute('COMMIT')
        except INTEGRITY_ERRORS:
            # Deux envois simultanés : l'index unique n'en garde qu'un.
            c.execute('ROLLBACK')
            flash(req,duplicate); return redirect(back)
    flash(req,f'Récompense « {reward["name"]} » utilisée : -{reward["cost"]} points.')
    return redirect(back)

@app.get('/business/{bid}/customers', response_class=HTMLResponse)
def customers(req: Request, bid: int, q: str = '', before: int | None = Query(default=None, gt=0)):
    _, business = business_access(req, bid, owner=True)
    query = q.strip()[:100]
    cursor = before if before is not None else 9223372036854775807
    params = [bid, cursor]
    search = ''
    if query:
        pattern = '%' + query.lower().replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
        search = "AND (LOWER(name) LIKE ? ESCAPE '!' OR phone LIKE ? ESCAPE '!' OR LOWER(card_code) LIKE ? ESCAPE '!')"
        params.extend([pattern, pattern, pattern])
    with connection() as c:
        rows = c.execute(f'''SELECT id,name,phone,card_code,points,lifetime_points
            FROM customers WHERE business_id=? AND id<? {search}
            ORDER BY id DESC LIMIT 51''', tuple(params)).fetchall()
    return render(req, 'customers.html', business=business, customers=rows[:50], query=query,
                  before=before, next_before=rows[49]['id'] if len(rows) > 50 else None)


def attach_items(c, rows):
    # Ajoute à chaque opération ses produits (copie figée au moment de la vente).
    ids = [row['id'] for row in rows]
    for row in rows:
        row['items'] = []
    if not ids:
        return rows
    by_id = {row['id']: row for row in rows}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for item in c.execute(f'''SELECT ledger_id,name,quantity,unit_price_centimes,unit_points,line_points
                FROM ledger_items WHERE ledger_id IN ({','.join('?' * len(chunk))}) ORDER BY ledger_id,name''', tuple(chunk)):
            by_id[item['ledger_id']]['items'].append(dict(item))
    return rows


@app.get('/business/{bid}/customers/{cid:int}', response_class=HTMLResponse)
def customer_detail(req: Request, bid: int, cid: int):
    # Fiche client en lecture seule, réservée au propriétaire du commerce.
    _, business = business_access(req, bid, owner=True)
    with connection() as c:
        client = c.execute('''SELECT id,name,phone,card_code,points,lifetime_points,created_at,
            linked_user_id IS NOT NULL AS linked FROM customers WHERE id=? AND business_id=?''', (cid, bid)).fetchone()
        if not client:
            raise HTTPException(404, 'Client introuvable dans ce commerce.')
        summary = c.execute('''SELECT COUNT(*) AS visits, COALESCE(SUM(amount_centimes),0) AS spent,
            MAX(created_at) AS last_visit FROM ledger WHERE business_id=? AND customer_id=? AND kind='earn'
            AND id NOT IN (SELECT ledger_id FROM reversals)''', (bid, cid)).fetchone()
        history = [dict(r) for r in c.execute('''SELECT l.id,l.kind,l.points_delta,l.amount_centimes,l.receipt_ref,
            l.created_at,u.name AS actor_name,COALESCE(l.reward_name,rw.name) AS reward_name,r.reason
            FROM ledger l JOIN users u ON u.id=l.actor_user_id LEFT JOIN rewards rw ON rw.id=l.reward_id
            LEFT JOIN reversals r ON r.ledger_id=l.id
            WHERE l.business_id=? AND l.customer_id=? ORDER BY l.id DESC LIMIT 200''', (bid, cid))]
        attach_items(c, history)
    return render(req, 'customer_detail.html', business=business, client=dict(client),
                  summary=dict(summary), history=history, page_title='Fiche client')


@app.get('/business/{bid}/rewards', response_class=HTMLResponse)
def rewards(req:Request,bid:int):
    u,b=business_access(req,bid,owner=True)
    with connection() as c:
        rows=[dict(r) for r in c.execute('SELECT * FROM rewards WHERE business_id=? ORDER BY active DESC,cost',(bid,))]
    return render(req,'rewards.html',business=b,rewards=rows)

@app.post('/business/{bid}/rewards')
def rewards_create(req:Request,bid:int):
    u,b=business_access(req,bid,owner=True)
    f=req.state.form
    name=str(f.get('name','')).strip()[:90]
    try: cost=int(f.get('cost','0'))
    except ValueError: cost=0
    if len(name)<2 or not (1<=cost<=100000):
        flash(req,'Renseignez une récompense et un coût de points valide.','error')
        return redirect(f'/business/{bid}/rewards')
    with connection() as c:
        c.execute('INSERT INTO rewards(business_id,name,cost) VALUES (?,?,?)',(bid,name,cost))
    flash(req,'Récompense ajoutée.')
    return redirect(f'/business/{bid}/rewards')

@app.post('/business/{bid}/rewards/{rid}')
def rewards_update(req:Request,bid:int,rid:int):
    # L'historique garde les points réellement débités ; seul le catalogue change.
    u,b=business_access(req,bid,owner=True)
    f=req.state.form
    name=str(f.get('name','')).strip()[:90]
    try: cost=int(f.get('cost','0'))
    except ValueError: cost=0
    if len(name)<2 or not (1<=cost<=100000):
        flash(req,'Renseignez un intitulé et un coût de points valide (1 à 100 000).','error')
        return redirect(f'/business/{bid}/rewards')
    with connection() as c:
        cur=c.execute('UPDATE rewards SET name=?,cost=? WHERE id=? AND business_id=?',(name,cost,rid,bid))
    if cur.rowcount!=1: raise HTTPException(404,'Récompense introuvable.')
    flash(req,'Récompense modifiée.')
    return redirect(f'/business/{bid}/rewards')

@app.post('/business/{bid}/rewards/{rid}/toggle')
def rewards_toggle(req:Request,bid:int,rid:int):
    u,b=business_access(req,bid,owner=True)
    with connection() as c:
        c.execute('UPDATE rewards SET active=1-active WHERE id=? AND business_id=?',(rid,bid))
    return redirect(f'/business/{bid}/rewards')

@app.get('/business/{bid}/settings', response_class=HTMLResponse)
def settings(req:Request,bid:int):
    u,b=business_access(req,bid,owner=True)
    with connection() as c:
        members=[dict(x) for x in c.execute('''SELECT u.id,u.name,u.email,bm.role,bm.enabled FROM business_members bm JOIN users u ON u.id=bm.user_id WHERE bm.business_id=?''',(bid,))]
        product_count = c.execute('SELECT COUNT(*) FROM dishes WHERE business_id=? AND active=1', (bid,)).fetchone()[0]
    return render(req,'settings.html',business=b,members=members,product_count=product_count)


@app.get('/business/{bid}/products', response_class=HTMLResponse)
def products(req: Request, bid: int):
    # Catalogue du commerce : seuls les produits actifs sont proposés à la vente.
    _, business = business_access(req, bid, owner=True)
    with connection() as c:
        rows = [dict(r) for r in c.execute('''SELECT id,name,description,price_centimes,points,active,
            LENGTH(image_jpeg) AS image_size FROM dishes WHERE business_id=? ORDER BY active DESC, name''', (bid,))]
    return render(req, 'products.html', business=business, products=rows, page_title='Produits')


def product_price(value):
    # Prix en DH saisi par le commerçant, stocké en centimes (0 à 100 000 DH).
    try:
        price = Decimal(str(value).strip().replace(',', '.'))
        if not price.is_finite() or not Decimal('0') <= price <= Decimal('100000') or price.as_tuple().exponent < -2:
            raise ValueError
        return int(price * 100)
    except (ValueError, InvalidOperation):
        raise ValueError('Prix invalide : indiquez un montant en DH, par exemple 25 ou 12,50.')


@app.post('/business/{bid}/dishes')
def save_dish(req: Request, bid: int):
    # Ajout ou modification d'un produit (nom, description, prix, points, photo).
    business_access(req, bid, owner=True)
    f = req.state.form
    back = f'/business/{bid}/products'
    name = str(f.get('name', '')).strip()
    description = str(f.get('description', '')).strip()[:300] or None
    try:
        points = int(f.get('points', ''))
        dish_id = int(f['dish_id']) if f.get('dish_id') else None
        if not 1 <= len(name) <= 80 or not 0 <= points <= 1000:
            raise ValueError
        if dish_id is not None and not 1 <= dish_id <= 2147483647:
            raise ValueError
    except ValueError:
        flash(req, 'Saisissez un nom de produit et un nombre entier de 0 à 1 000 points.', 'error')
        return redirect(back)
    raw_image = str(f.get('image', ''))
    try:
        price = product_price(f.get('price', ''))
        if len(raw_image) > 2_800_000:
            raise ValueError('Photo trop volumineuse (2 Mo maximum).')
        image = decode_image(raw_image, (480, 480), 'JPEG') if raw_image else None
    except ValueError as err:
        flash(req, str(err), 'error')
        return redirect(back)
    try:
        with connection() as c:
            if dish_id is None:
                c.execute('INSERT INTO dishes(business_id,name,description,price_centimes,points,image_jpeg) VALUES(?,?,?,?,?,?)',
                          (bid, name, description, price, points, image))
            else:
                result = c.execute('UPDATE dishes SET name=?,description=?,price_centimes=?,points=? WHERE business_id=? AND id=?',
                                   (name, description, price, points, bid, dish_id))
                if not result.rowcount:
                    raise HTTPException(404, 'Produit introuvable dans ce commerce.')
                if image is not None or f.get('remove_image') == '1':
                    c.execute('UPDATE dishes SET image_jpeg=? WHERE business_id=? AND id=?', (image, bid, dish_id))
    except INTEGRITY_ERRORS:
        flash(req, 'Un produit porte déjà ce nom dans votre catalogue.', 'error')
        return redirect(back)
    flash(req, 'Produit enregistré.')
    return redirect(back)


@app.post('/business/{bid}/dishes/{did}/toggle')
def toggle_dish(req: Request, bid: int, did: int):
    # Désactiver retire le produit de la vente ; l'historique garde ses lignes.
    business_access(req, bid, owner=True)
    with connection() as c:
        cur = c.execute('UPDATE dishes SET active=1-active WHERE id=? AND business_id=?', (did, bid))
    if cur.rowcount != 1:
        raise HTTPException(404, 'Produit introuvable dans ce commerce.')
    flash(req, 'Disponibilité du produit mise à jour.')
    return redirect(f'/business/{bid}/products')


@app.get('/business/{bid}/products/{did}.jpg')
def product_photo(req: Request, bid: int, did: int):
    # Photo visible uniquement par l'équipe du commerce (propriétaire et caissiers).
    business_access(req, bid)
    with connection() as c:
        row = c.execute('SELECT image_jpeg FROM dishes WHERE id=? AND business_id=?', (did, bid)).fetchone()
    if not row or not row[0]:
        raise HTTPException(404, 'Photo absente.')
    return Response(bytes(row[0]), media_type='image/jpeg', headers={'Cache-Control': 'private, max-age=600'})

@app.post('/business/{bid}/settings')
def settings_save(req:Request,bid:int):
    u,b=business_access(req,bid,owner=True)
    f=req.state.form
    name=str(f.get('name','')).strip()[:100]
    try: rate=int(f.get('points_per_10mad','0'))
    except ValueError: rate=0
    if not name or not 1<=rate<=100:
        flash(req,'Nom et barème valides requis (1 à 100 points / 10 DH).','error')
        return redirect(f'/business/{bid}/settings')
    with connection() as c:
        c.execute('UPDATE businesses SET name=?,points_per_10mad=? WHERE id=?',(name,rate,bid))
    flash(req,'Paramètres enregistrés.')
    return redirect(f'/business/{bid}/settings')

@app.post('/business/{bid}/staff')
def add_cashier(req:Request,bid:int):
    u,b=business_access(req,bid,owner=True)
    f=req.state.form
    name=str(f.get('name','')).strip()[:80]
    email=str(f.get('email','')).strip().lower()[:190]
    pw=str(f.get('password',''))
    if len(name)<2 or not 10 <= len(pw) <= 1024 or not re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$',email):
        flash(req,'Renseignez un nom, un email et un mot de passe de 10 caractères minimum.','error')
        return redirect(f'/business/{bid}/settings')
    password_hash = hash_password(pw)
    try:
        with connection() as c:
            c.execute('BEGIN IMMEDIATE')
            uid=c.execute('INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)',
                  (name,email,password_hash,'merchant',now())).lastrowid
            c.execute('INSERT INTO business_members(business_id,user_id,role) VALUES(?,?,?)',(bid,uid,'cashier'))
            c.execute('COMMIT')
    except INTEGRITY_ERRORS:
        flash(req,'Email déjà attribué à un autre compte.','error')
        return redirect(f'/business/{bid}/settings')
    flash(req,'Compte caissier créé.')
    return redirect(f'/business/{bid}/settings')

@app.get('/wallet', response_class=HTMLResponse)
def wallet(req:Request):
    u=require(req,'customer')
    with connection() as c:
        rows=[dict(row) for row in c.execute('''SELECT c.*,b.name business_name,b.points_per_10mad,b.logo_png IS NOT NULL AS has_logo FROM customers c
            JOIN businesses b ON b.id=c.business_id WHERE c.linked_user_id=? AND b.active=1 ORDER BY b.name''',(u['id'],))]
        rewards_by_business = {row['business_id']: [] for row in rows}
        rewards = c.execute('''SELECT r.business_id, r.name, r.cost FROM rewards r
            JOIN businesses b ON b.id=r.business_id WHERE b.active=1 AND r.active=1
            AND EXISTS(SELECT 1 FROM customers c WHERE c.business_id=r.business_id AND c.linked_user_id=?)
            ORDER BY r.business_id, r.cost''', (u['id'],))
        for reward in rewards:
            rewards_by_business[reward['business_id']].append(dict(reward))
        history = {row['id']: card_history(c, row['id'], 3) for row in rows}
    return render(req,'wallet.html',memberships=rows,rewards_by_business=rewards_by_business,history=history,wallet_services=wallet_config())


def card_history(c, cid, limit):
    # Opérations d'une carte vues par son titulaire : date, points, produits, annulation.
    rows = [dict(r) for r in c.execute('''SELECT l.id,l.kind,l.points_delta,l.amount_centimes,l.created_at,
        COALESCE(l.reward_name, rw.name) AS reward_name, r.ledger_id IS NOT NULL AS reversed FROM ledger l
        LEFT JOIN rewards rw ON rw.id=l.reward_id LEFT JOIN reversals r ON r.ledger_id=l.id
        WHERE l.customer_id=? ORDER BY l.id DESC LIMIT ?''', (cid, limit))]
    return attach_items(c, rows)

@app.get('/wallet/claim', response_class=HTMLResponse)
def claim_page(req:Request):
    require(req,'customer')
    return render(req,'claim.html')

@app.post('/wallet/claim')
def claim(req:Request):
    u=require(req,'customer')
    f=req.state.form
    code=str(f.get('claim_code','')).strip()
    digest=hashlib.sha256(code.encode()).hexdigest()
    with connection() as c:
        c.execute('BEGIN IMMEDIATE')
        row=c.execute('SELECT id,linked_user_id FROM customers WHERE claim_hash=?',(digest,)).fetchone()
        if not row or row['linked_user_id'] is not None:
            c.execute('ROLLBACK')
            flash(req,'Code incorrect, expiré ou déjà utilisé.','error')
            return redirect('/wallet/claim')
        c.execute('UPDATE customers SET linked_user_id=?,claim_hash=NULL WHERE id=?',(u['id'],row['id']))
        c.execute('COMMIT')
    flash(req,'Carte liée à votre compte ZIDLY avec succès !')
    return redirect('/wallet')

@app.get('/wallet/card/{cid:int}', response_class=HTMLResponse)
def wallet_card_detail(req:Request,cid:int):
    card=authorized_card(req,cid)
    user=current_user(req)
    claim=None
    one_time=req.session.pop('guest_claim',None)
    if isinstance(one_time,dict) and one_time.get('cid')==cid and not user:
        claim=one_time.get('code')
    with connection() as c:
        history=card_history(c,cid,30)
    return render(req,'card_detail.html',card=card,claim=claim,history=history,
                  is_guest=(not user),wallet_services=wallet_config())

@app.get('/wallet/card/{cid}.png')
def wallet_card(req:Request,cid:int):
    card=authorized_card(req,cid)
    img=qrcode.make(card['card_code'],error_correction=qrcode.constants.ERROR_CORRECT_M,
                    box_size=12,border=4)
    bio=io.BytesIO()
    img.save(bio,'PNG');bio.seek(0)
    return StreamingResponse(bio,media_type='image/png',headers={'Cache-Control':'private, no-store',
                  'Content-Disposition':f'inline; filename="zidly-carte-{cid}.png"'})

# ---- QR onboarding magasin / Wallet integration ----
def guest_membership(req, business_id):
    # Une carte express reste accessible depuis sa session navigateur signée.
    ids = req.session.get('guest_cards', [])
    if not isinstance(ids, list): return None
    with connection() as c:
        for cid in ids:
            if not isinstance(cid, int): continue
            row = c.execute('''SELECT c.id FROM customers c WHERE c.id=?
                AND c.business_id=? AND c.linked_user_id IS NULL''', (cid,business_id)).fetchone()
            if row: return row['id']
    return None


def authorized_card(req, cid):
    # Le compte client OU la session visiteur doit être propriétaire de la carte.
    user=current_user(req)
    with connection() as c:
        row=c.execute('''SELECT c.*,b.name AS business_name,b.slug AS business_slug,b.brand_color, b.logo_png IS NOT NULL AS has_logo
            FROM customers c JOIN businesses b ON b.id=c.business_id
            WHERE c.id=? AND b.active=1''',(cid,)).fetchone()
    if not row: raise HTTPException(404,'Carte introuvable.')
    if user and user['role']=='customer' and row['linked_user_id']==user['id']:
        return dict(row)
    if row['linked_user_id'] is None and cid in req.session.get('guest_cards',[]):
        return dict(row)
    if not user: raise HTTPException(401,'Connectez-vous ou utilisez votre navigateur d’inscription.')
    raise HTTPException(403,'Accès à cette carte non autorisé.')

def find_live_business(slug):
    with connection() as c:
        row=c.execute('SELECT * FROM businesses WHERE slug=? AND active=1',(slug,)).fetchone()
    if not row: raise HTTPException(404,'Ce programme de fidélité est indisponible.')
    return dict(row)

@app.get('/join/{slug}', response_class=HTMLResponse, name='join_business')
def join_business(req:Request, slug:str):
    business=find_live_business(slug)
    user=current_user(req)
    linked=False
    member_id=None
    if user and user['role']=='customer':
        with connection() as c:
            row=c.execute('SELECT id FROM customers WHERE business_id=? AND linked_user_id=?',(business['id'],user['id'])).fetchone()
            if row: linked=True; member_id=row['id']
    elif not user:
        member_id=guest_membership(req,business['id'])
    return render(req,'join.html',business=business,linked=linked,member_id=member_id,join_url=base_url(req)+f'/join/{slug}')

@app.post('/join/{slug}/express')
def join_express(req:Request,slug:str):
    # Inscription express sans application, email ou téléphone.
    business=find_live_business(slug)
    user=current_user(req)
    if user:
        if user['role']!='customer': raise HTTPException(403,'Compte professionnel non autorisé.')
        return redirect(f'/join/{slug}')
    existing=guest_membership(req,business['id'])
    if existing: return redirect(f'/wallet/card/{existing}')
    f=req.state.form
    name=str(f.get('name','')).strip()[:80]
    if len(name)<2:
        flash(req,'Indiquez au minimum votre prénom pour créer une carte.','error')
        return redirect(f'/join/{slug}')
    if not signup_allowed(req, 'express', str(business['id'])):
        flash(req, SIGNUP_LIMIT_MESSAGE, 'error')
        return redirect(f'/join/{slug}')
    card='ZDL-'+secrets.token_hex(12).upper()
    claim='ZIDLY-'+secrets.token_urlsafe(20)
    with connection() as c:
        cid=c.execute('''INSERT INTO customers(business_id,name,card_code,claim_hash,created_at)
            VALUES(?,?,?,?,?)''',(business['id'],name,card,hashlib.sha256(claim.encode()).hexdigest(),now())).lastrowid
    guest_ids=req.session.get('guest_cards',[])
    if not isinstance(guest_ids,list): guest_ids=[]
    req.session['guest_cards']=(guest_ids+[cid])[-20:]
    req.session['guest_claim']={'cid':cid,'code':claim}
    return redirect(f'/wallet/card/{cid}')

@app.post('/join/{slug}')
def join_register(req:Request,slug:str):
    business=find_live_business(slug)
    user=current_user(req)
    f=req.state.form
    if user and user['role']!='customer':
        raise HTTPException(403,'Connectez-vous avec un compte consommateur pour rejoindre ce programme.')
    if not user:
        name=str(f.get('name','')).strip()[:80]
        email=str(f.get('email','')).strip().lower()[:190]
        pw=str(f.get('password',''))
        if len(name)<2 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+',email) or not 10 <= len(pw) <= 1024:
            flash(req,'Indiquez un nom, un email valide et un mot de passe de 10 caractères minimum.','error')
            return redirect(f'/join/{slug}')
        if not signup_allowed(req, 'account'):
            flash(req, SIGNUP_LIMIT_MESSAGE, 'error')
            return redirect(f'/join/{slug}')
        password_hash = hash_password(pw)
        try:
            with connection() as c:
                c.execute('BEGIN IMMEDIATE')
                uid=c.execute('INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)',
                    (name,email,password_hash,'customer',now())).lastrowid
                cid=c.execute('''INSERT INTO customers(business_id,name,linked_user_id,card_code,created_at)
                    VALUES(?,?,?,?,?)''',(business['id'],name,uid,'ZDL-'+secrets.token_hex(8).upper(),now())).lastrowid
                c.execute('COMMIT')
        except INTEGRITY_ERRORS:
            flash(req,'Ce compte existe déjà. Connectez-vous pour créer votre carte.','error')
            return redirect(f'/join/{slug}')
        req.session.clear()
        req.session['uid']=uid
        req.session['csrf']=secrets.token_urlsafe(24)
    else:
        with connection() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute('SELECT id FROM customers WHERE business_id=? AND linked_user_id=?',(business['id'],user['id'])).fetchone()
            if row:
                cid=row['id']
            else:
                try:
                    cid=c.execute('''INSERT INTO customers(business_id,name,linked_user_id,card_code,created_at)
                        VALUES(?,?,?,?,?)''',(business['id'],user['name'],user['id'],'ZDL-'+secrets.token_hex(12).upper(),now())).lastrowid
                except INTEGRITY_ERRORS:
                    c.execute('ROLLBACK')
                    flash(req,'Impossible de créer votre carte. Contactez le restaurant.','error')
                    return redirect(f'/join/{slug}')
            c.execute('COMMIT')
    flash(req,f'Votre carte de fidélité {business["name"]} est prête !')
    return redirect(f'/wallet/card/{cid}')

@app.get('/business/{bid}/join-qr', response_class=HTMLResponse)
def business_join_qr(req:Request,bid:int):
    user,business=business_access(req,bid,owner=True)
    url=base_url(req)+f'/join/{business["slug"]}'
    return render(req,'join_qr.html',business=business,join_url=url,phone_ready=('127.0.0.1' not in url and 'localhost' not in url))

@app.get('/business/{bid}/join-qr.png')
def business_join_qr_image(req:Request,bid:int):
    user,business=business_access(req,bid,owner=True)
    url=base_url(req)+f'/join/{business["slug"]}'
    img=qrcode.make(url)
    bio=io.BytesIO();img.save(bio,'PNG');bio.seek(0)
    return StreamingResponse(bio,media_type='image/png',headers={'Cache-Control':'private, no-store'})

@app.get('/wallet/apple/{cid}.pkpass')
def apple_pass(req:Request,cid:int):
    # Autoriser la carte d'un client connecté OU une carte express issue de ce navigateur.
    # Ne jamais autoriser un accès au Wallet sur simple numéro de carte non vérifié.
    card=authorized_card(req,cid)
    if not wallet_config()['apple']:
        raise HTTPException(503,'Apple Wallet non configuré : identifiant Pass Type, certificat et clé requis.')
    try:
        blob=build_apple_pass(card)
    except (OSError,subprocess.CalledProcessError) as exc:
        raise HTTPException(503,'Signature Apple Wallet indisponible. Vérifiez vos certificats.') from exc
    return Response(blob,media_type='application/vnd.apple.pkpass',headers={
        'Content-Disposition':f'attachment; filename="zidly-{cid}.pkpass"',
        'Cache-Control':'private, no-store'})

DEFAULT_BRAND_COLOR = '#16a34a'


def brand_palette(color):
    # Couleurs de la carte Wallet selon le commerce, texte lisible sur fond clair ou foncé.
    color = color if isinstance(color, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', color) else DEFAULT_BRAND_COLOR
    rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
    light = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2] > 160
    return {
        'hex': color.upper(), 'rgb': rgb,
        'fg': (17, 23, 20) if light else (255, 255, 255),
        'label': (55, 65, 60) if light else (229, 255, 235),
    }


def css_rgb(values):
    return 'rgb({},{},{})'.format(*values)


def apple_pass_content(card):
    palette = brand_palette(card.get('brand_color'))
    return {
      'formatVersion':1,
      'passTypeIdentifier':os.environ['ZIDLY_APPLE_PASS_TYPE_ID'],
      'serialNumber':f'zidly-{card["id"]}',
      'teamIdentifier':os.environ['ZIDLY_APPLE_TEAM_ID'],
      'organizationName':'ZIDLY',
      'description':f'Fidélité {card["business_name"]}',
      'logoText':card['business_name'],
      'foregroundColor':css_rgb(palette['fg']),
      'labelColor':css_rgb(palette['label']),
      'backgroundColor':css_rgb(palette['rgb']),
      'generic':{
        'primaryFields':[{'key':'points','label':'POINTS','value':card['points']}],
        'secondaryFields':[{'key':'member','label':'CLIENT','value':card['name']}],
        'auxiliaryFields':[{'key':'id','label':'IDENTIFIANT','value':card['card_code']}]
      },
      'barcode':{'format':'PKBarcodeFormatQR','message':card['card_code'],'messageEncoding':'iso-8859-1'},
      'barcodes':[{'format':'PKBarcodeFormatQR','message':card['card_code'],'messageEncoding':'iso-8859-1'}]
    }


def build_apple_pass(card):
    from PIL import Image,ImageDraw,ImageFont
    content=apple_pass_content(card)
    palette=brand_palette(card.get('brand_color'))
    with tempfile.TemporaryDirectory() as tmp:
        folder=Path(tmp)
        (folder/'pass.json').write_text(json.dumps(content,ensure_ascii=False),encoding='utf-8')
        for name,size in [('icon.png',(29,29)),('icon@2x.png',(58,58)),('logo.png',(160,50)),('logo@2x.png',(320,100))]:
            image=Image.new('RGBA',size,palette['rgb']+(255,))
            d=ImageDraw.Draw(image)
            d.text((int(size[0]*0.12),int(size[1]*0.10)),'Z',fill=palette['fg'],font=ImageFont.load_default())
            image.save(folder/name)
        contents=[x for x in folder.iterdir() if x.is_file()]
        manifest={x.name:hashlib.sha1(x.read_bytes()).hexdigest() for x in contents}
        (folder/'manifest.json').write_text(json.dumps(manifest,sort_keys=True),encoding='utf-8')
        cmd=['openssl','smime','-sign','-binary','-in',str(folder/'manifest.json'),
           '-signer',os.environ['ZIDLY_APPLE_CERT_FILE'],'-inkey',os.environ['ZIDLY_APPLE_KEY_FILE'],
           '-certfile',os.environ['ZIDLY_APPLE_WWDR_FILE'],'-outform','DER','-out',str(folder/'signature')]
        if os.getenv('ZIDLY_APPLE_KEY_PASSWORD'):
            cmd.extend(['-passin','env:ZIDLY_APPLE_KEY_PASSWORD'])
        subprocess.run(cmd,check=True,capture_output=True,timeout=15)
        bio=io.BytesIO()
        with zipfile.ZipFile(bio,'w',zipfile.ZIP_DEFLATED) as zipout:
            for f in folder.iterdir(): zipout.write(f,arcname=f.name)
        return bio.getvalue()

@app.get('/wallet/google/{cid}')
def google_pass(req:Request,cid:int):
    # Mêmes règles d'accès que le QR personnel, y compris les inscriptions express.
    card=authorized_card(req,cid)
    if not wallet_config()['google']:
        raise HTTPException(503,'Google Wallet non configuré : compte émetteur, clé et domaine HTTPS requis.')
    try:
        import jwt
        service=json.loads(Path(os.environ['ZIDLY_GOOGLE_SERVICE_ACCOUNT_FILE']).read_text(encoding='utf-8'))
        issuer=os.environ['ZIDLY_GOOGLE_ISSUER_ID']
        class_id=f'{issuer}.zidly_business_{card["business_id"]}'
        object_id=f'{issuer}.zidly_card_{card["id"]}'
        logo=os.getenv('ZIDLY_GOOGLE_LOGO_URL','').strip() or base_url(req)+'/static/zidly-wallet-logo.png'
        new_class={
          'id':class_id,'issuerName':'ZIDLY','reviewStatus':'UNDER_REVIEW',
          'programName':card['business_name'],
          'programLogo':{'sourceUri':{'uri':logo}},
          'hexBackgroundColor':brand_palette(card.get('brand_color'))['hex'],
          'accountIdLabel':'Carte ZIDLY'
        }
        obj={'id':object_id,'classId':class_id,'state':'ACTIVE',
             'accountName':card['name'],'accountId':card['card_code'],
             'barcode':{'type':'QR_CODE','value':card['card_code']},
             'loyaltyPoints':{'label':'Points ZIDLY','balance':{'int':card['points']}}}
        payload={'iss':service['client_email'],'aud':'google','origins':[base_url(req)],
           'typ':'savetowallet','payload':{'loyaltyClasses':[new_class],'loyaltyObjects':[obj]}}
        token=jwt.encode(payload,service['private_key'],algorithm='RS256')
    except (KeyError,ValueError,OSError,ImportError) as exc:
        raise HTTPException(503,'Configuration Google Wallet incorrecte.') from exc
    return RedirectResponse('https://pay.google.com/gp/v/save/'+token,status_code=302)

@app.get('/health')
async def health():
    return {'status': 'ok', 'service': 'zidly'}


@app.get('/ready')
def ready():
    try:
        with connection() as c:
            c.execute('SELECT 1 FROM users LIMIT 1')
    except DB_OPERATION_ERRORS:
        return JSONResponse({'status': 'unavailable'}, status_code=503)
    return {'status': 'ok'}

def seed_demo():
    """Ajoute des comptes FICTIFS seulement si la BDD est vide."""
    if PRODUCTION or DATABASE_URL: raise RuntimeError("Démonstration interdite sur une base distante ou en production")
    init_db()
    with connection() as c:
        if c.execute('SELECT COUNT(*) FROM users').fetchone()[0]:
            print('Base déjà remplie. Aucun compte démo ajouté.')
            return
        c.execute('BEGIN IMMEDIATE')
        demo=[('Admin ZIDLY','admin@demo.zidly.local','admin'),
              ('Nadia, Snack Atlas','snack@demo.zidly.local','merchant'),
              ('Karim, Café Marina','cafe@demo.zidly.local','merchant'),
              ('Amina Cliente','amina@demo.zidly.local','customer'),
              ('Yassine Caissier','caisse@demo.zidly.local','merchant')]
        ids={}
        demo_hash=hash_password('DemoZidly2026!')
        for name,email,role in demo:
            ids[email]=c.execute('INSERT INTO users(name,email,password_hash,role,created_at) VALUES (?,?,?,?,?)',
                                 (name,email,demo_hash,role,now())).lastrowid
        b1=c.execute('INSERT INTO businesses(name,slug,created_at) VALUES(?,?,?)',('Snack Atlas','snack-atlas',now())).lastrowid
        b2=c.execute('INSERT INTO businesses(name,slug,created_at) VALUES(?,?,?)',('Café Marina','cafe-marina',now())).lastrowid
        for bid,email,role in [(b1,'snack@demo.zidly.local','owner'),(b2,'cafe@demo.zidly.local','owner'),(b1,'caisse@demo.zidly.local','cashier')]:
            c.execute('INSERT INTO business_members(business_id,user_id,role) VALUES(?,?,?)',(bid,ids[email],role))
        for bid, rr in [(b1,[('Frites offertes',15),('Burger offert',35),('Menu offert',60)]),
                        (b2,[('Espresso offert',10),('Cappuccino offert',25),('Petit déjeuner',55)])]:
            for name,cost in rr: c.execute('INSERT INTO rewards(business_id,name,cost) VALUES(?,?,?)',(bid,name,cost))
        for bid,code,points,phone in [(b1,'ZDL-DEMOATLAS001',28,'0600000001'),
                                    (b2,'ZDL-DEMOMARINA01',12,'0600000002')]:
            cid=c.execute('''INSERT INTO customers(business_id,name,phone,linked_user_id,card_code,points,lifetime_points,created_at)
                VALUES (?,?,?,?,?,?,?,?)''',(bid,'Amina Cliente',phone,ids['amina@demo.zidly.local'],code,points,points,now())).lastrowid
            c.execute('''INSERT INTO ledger(business_id,customer_id,actor_user_id,kind,points_delta,amount_centimes,created_at)
                 VALUES (?,?,?,?,?,?,?)''',(bid,cid,ids['snack@demo.zidly.local' if bid==b1 else 'cafe@demo.zidly.local'],
                                                'earn',points,points*1000,now()))
        c.execute('COMMIT')
    print('Démo installée : mot de passe pour tous les comptes = DemoZidly2026!')

from final_modules import install
install(globals())
from sales_module import install as install_sales
install_sales(globals())

if __name__=='__main__':
    init_db()
    if '--create-admin' in sys.argv:
        email=input('Email administrateur : ').strip().lower()
        pw=getpass.getpass('Mot de passe (12 caractères minimum) : ')
        if not 12 <= len(pw) <= 1024 or '@' not in email or (DATABASE_URL and email.endswith('@demo.zidly.local')) or pw!=getpass.getpass('Confirmer : '): raise SystemExit('Informations invalides.')
        with connection() as c:
            c.execute('INSERT INTO users(name,email,password_hash,role,created_at) VALUES(?,?,?,?,?)',('Administrateur',email,hash_password(pw),'admin',now()))
        print('Administrateur créé.')
    elif '--reset-password' in sys.argv:
        email=input('Email du compte : ').strip().lower()
        pw=getpass.getpass('Nouveau mot de passe (12 caractères minimum) : ')
        if not 12 <= len(pw) <= 1024 or pw!=getpass.getpass('Confirmer : '): raise SystemExit('Mot de passe invalide.')
        with connection() as c:
            cur=c.execute('UPDATE users SET password_hash=?,session_version=session_version+1 WHERE email=?',(hash_password(pw),email))
            if cur.rowcount!=1: raise SystemExit('Compte introuvable.')
        print('Mot de passe réinitialisé. Sessions invalidées.')
    elif '--seed-demo' in sys.argv:
        seed_demo()
    else:
        print('ZIDLY : ouvrez http://127.0.0.1:8000')
        uvicorn.run(app,host=os.getenv('ZIDLY_HOST','127.0.0.1'),port=int(os.getenv('ZIDLY_PORT','8000')))
